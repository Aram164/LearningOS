"""Tests for conversational canonical note.create admission with publish CODE (U2.3 / F2a / B-05 / N-05)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import test_research_memory as trm

from learning_os.adapters import obsidian_chat, obsidian_chat_proposals
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat
from learning_os.adapters.obsidian_chat_core import ChatContext, Scope
from learning_os.adapters.obsidian_chat_proposals import (
    handle_reply,
    load_proposal,
    reconcile_all,
    submit,
    validate_proposal,
)
from learning_os.store.loader import parse_frontmatter


def _setup_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    world = trm._setup_world(mini_repo)
    for ctx_path in sorted((world / "work" / "active").glob("*/CONTEXT.md")):
        text = ctx_path.read_text(encoding="utf-8")
        if "## Objective" not in text:
            ctx_path.write_text(
                text.rstrip()
                + "\n\n## Objective\n\nSynthetic research workspace.\n\n"
                "## Current Scope\n\nPrimary materials only.\n\n"
                "## Open Questions\n\nNone.\n\n"
                "## Next Action\n\nVerify claims.\n",
                encoding="utf-8",
            )
    cfg = world / ".codex" / "config.toml"
    cfg.parent.mkdir(mode=0o755, exist_ok=True)
    src = Path(__file__).resolve().parents[1] / ".codex" / "config.toml"
    cfg.write_bytes(src.read_bytes())
    subprocess.run(["git", "init", "-q", str(world)], check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=world, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=world, check=True)
    subprocess.run(["git", "add", "."], cwd=world, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=world, check=True)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return world, state_dir


def _request(root: Path, message: str, *, resume: bool = False, chat_id: str = "chat-u23-note") -> ChatRequest:
    return ChatRequest(
        chat_id=chat_id,
        resume=resume,
        nonce="0" * 16,
        user_message=message,
        context=ChatContext(
            vault_path=root,
            active_file_path=None,
            active_file_text=None,
            selection=None,
            cursor=None,
        ),
    )


def _mock_turn(
    monkeypatch: pytest.MonkeyPatch,
    capability: str,
    proposal_payload: dict[str, object] | None,
    *,
    answer_markdown: str = "I prepared a canonical public-intended note proposal.",
    thread_id: str = "11111111-1111-4111-8111-111111111111",
) -> None:
    proposed = None if proposal_payload is None else {
        "capability": capability,
        "payload_json": json.dumps(proposal_payload),
        "rationale": "Explicit canonical note publication requested by operator.",
    }
    response_json = json.dumps({"answer_markdown": answer_markdown, "proposal": proposed})

    def _fake_turn(root, cmd, env, prompt, stderr_path, cb, *, provider=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, prompt, provider
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        cb(thread_id)
        return 0, response_json

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _fake_turn)


def _extract_publish_code(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("Reply `publish ") and "` to publish" in line:
            return line.split("Reply `publish ", 1)[1].split("`", 1)[0]
    raise AssertionError(f"publish code not found in:\n{output}")


def _extract_yes_code(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("Reply `yes ") and "` to apply" in line:
            return line.split("Reply `yes ", 1)[1].split("`", 1)[0]
    raise AssertionError(f"yes code not found in:\n{output}")


def _sample_claims(claim_id: str = "claim-ev-definition") -> list[dict[str, object]]:
    return [{
        "claim_id": claim_id,
        "statement": "Expected value weights outcomes by probabilities.",
        "conditions": {"dataset": "Finite Discrete Toy", "assumptions": ["finite outcomes"]},
        "limitations": "Synthetic one-page textbook fixture only.",
        "evidence": [{
            "source_id": trm.SRC,
            "material_relpath": trm.BOOK,
            "evidence_type": "text-quote",
            "page_start": 1,
            "page_end": 1,
            "exact_quote": "Expected value weights outcomes by probabilities.",
        }],
    }]


def _claim_block(claim_id: str = "claim-ev-definition") -> str:
    return (
        f"<!-- los-claim:begin id={claim_id} -->\n"
        "> **Statement:** Expected value weights outcomes by probabilities.\n"
        f"<!-- los-claim:end id={claim_id} -->\n"
    )


def _sample_note_payload(
    note_id: str = "note-ev-canon",
    *,
    body: str | None = None,
    claims: list[dict[str, object]] | None = None,
    claim_refs: list[dict[str, object]] | None = None,
    supersedes: list[str] | None = None,
) -> dict[str, object]:
    note: dict[str, object] = {
        "id": note_id,
        "title": "Expected Value Synthesis",
        "path": f"knowledge/notes/probability/{note_id}.md",
        "role": "synthesis",
        "concepts": ["concept-expected-value"],
        "sources": [trm.SRC],
        "contexts": [trm.WS_DELEGATED],
    }
    if claims is not None:
        note["claims"] = claims
    if claim_refs is not None:
        note["claim_refs"] = claim_refs
    if supersedes is not None:
        note["supersedes"] = supersedes
    default_body = "# Expected Value Synthesis\n\n"
    if claims:
        default_body += "\n".join(_claim_block(str(c["claim_id"])) for c in claims) + "\n"
    else:
        default_body += "Expected value weights outcomes by probabilities.\n"
    return {
        "note": note,
        "body": body or default_body,
    }


def test_note_create_requires_explicit_publication_intent_and_rejects_private_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thesis research stays private by default unless explicit publication intent is stated."""
    def unexpected(*_args, **_kwargs):
        pytest.fail("refusal must precede any Core call")

    monkeypatch.setattr(obsidian_chat_proposals, "load_repo", unexpected)
    monkeypatch.setattr(obsidian_chat_proposals, "run_core", unexpected)
    scope = Scope("workspace", None, None, None, None, workspace_id=trm.WS_DELEGATED)
    proposed = {"capability": "note.create", "payload_json": json.dumps(_sample_note_payload()), "rationale": "x"}

    for msg in (
        "Save this thesis research finding for later.",
        "Record what we found in our research notes.",
        "Do not publish this note; keep it private.",
    ):
        with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="private in R1 by default"):
            validate_proposal(tmp_path, proposed, scope, msg)

    validated = validate_proposal(tmp_path, proposed, scope, "Publish a canonical public note for expected value.")
    assert validated.capability == "note.create"


@pytest.mark.parametrize(("bad_payload", "match"), [
    ({"note": {"id": "note-bad", "title": "Bad", "path": "knowledge/notes/probability/note-bad.md"}, "body": "---\nid: note-bad\n---\n\nHi\n"}, "frontmatter"),
    ({"note": {"id": "note-bad", "title": "Bad", "path": "notes/note-bad.md"}, "body": "Hi\n"}, "note.path"),
    ({"note": {"id": "note-bad", "title": "Bad", "path": "knowledge/notes/probability/other.md"}, "body": "Hi\n"}, "note-id"),
    ({"note": {"id": "note-bad", "title": "Bad", "path": "knowledge/notes/probability/note-bad.md", "role": "reference"}, "body": "Hi\n"}, "note.role"),
    ({"note": {"id": "note-bad", "title": "Bad", "path": "knowledge/notes/probability/note-bad.md", "authorship": "user"}, "body": "Hi\n"}, "note"),
    ({
        "note": {
            "id": "note-bad",
            "title": "Bad",
            "path": "knowledge/notes/probability/note-bad.md",
            "claims": [{
                "claim_id": "claim-x",
                "statement": "S",
                "origin": {"observation_id": "obs-" + "a" * 24, "relation": "preserves"},
                "evidence": [{"source_id": trm.SRC, "material_relpath": trm.BOOK, "evidence_type": "text-quote", "page_start": 1, "page_end": 1, "exact_quote": "S"}],
            }],
        },
        "body": "S\n",
    }, "invalid"),
    ({"note": {"id": "note-bad", "title": "Bad", "path": "knowledge/notes/probability/note-bad.md"}, "body": "Hi\n", "body_file": "/etc/passwd"}, "inline"),
])
def test_note_create_rejects_malformed_or_forbidden_fields(
    tmp_path: Path, bad_payload: dict[str, object], match: str,
) -> None:
    scope = Scope("workspace", None, None, None, None, workspace_id=trm.WS_DELEGATED)
    proposed = {"capability": "note.create", "payload_json": json.dumps(bad_payload), "rationale": "x"}
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match=match):
        validate_proposal(tmp_path, proposed, scope, "Publish this canonical note.")


def test_note_create_full_preview_publish_code_and_no_auto_commit(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Long note preview is untruncated; requires publish CODE; writes rough unreviewed note with zero git commit."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=world, capture_output=True, text=True, check=True).stdout.strip()
    body_lines = ["# Long Canonical Note", "", _claim_block(), ""]
    body_lines.extend(f"Detail line {idx:03d}: verified derivation step {idx}." for idx in range(1, 90))
    payload = _sample_note_payload(body="\n".join(body_lines) + "\n", claims=_sample_claims())

    _mock_turn(monkeypatch, "note.create", payload)
    assert handle_chat(world, _request(world, "Publish a canonical note for expected value."), lambda: "/fake/codex") == 0
    out1 = capsys.readouterr().out
    code = _extract_publish_code(out1)

    dest = world / "knowledge/notes/probability/note-ev-canon.md"
    assert not dest.exists()
    assert "Create canonical public-intended note" in out1
    assert "agent-drafted (obsidian-chat:codex), operator-published" in out1
    assert "Conditions:" in out1 and "finite outcomes" in out1
    assert "Limitations: Synthetic one-page textbook fixture only." in out1
    assert "Detail line 001:" in out1
    assert "Detail line 089:" in out1
    assert "more lines" not in out1
    assert "human review remains in UI" in out1

    # Ordinary approval verbs MUST NOT publish canonical notes.
    for wrong in (f"yes {code}", f"ja {code}", f"apply {code}", "publish", "publish 0000"):
        assert handle_chat(world, _request(world, wrong, resume=True), lambda: "/fake/codex") == 0
        reply_out = capsys.readouterr().out
        assert "publish" in reply_out
        assert not dest.exists()

    # Exact publish CODE writes the canonical note cleanly.
    assert handle_chat(world, _request(world, f"publish {code}", resume=True), lambda: "/fake/codex") == 0
    out2 = capsys.readouterr().out
    assert "Published the checked change (receipt " in out2
    assert dest.is_file()

    meta, written_body = parse_frontmatter(dest.read_text(encoding="utf-8"), dest)
    assert meta["id"] == "note-ev-canon"
    assert meta["state"] == "rough"
    assert meta["authorship"] == "operator-drafted"
    assert meta["semantic_review"] == "unreviewed"
    assert meta["claims"][0]["assessments"] == []
    assert "Detail line 089: verified derivation step 89." in written_body

    # No auto-commit / auto-push of scientific content.
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=world, capture_output=True, text=True, check=True).stdout.strip()
    assert head_before == head_after
    status = subprocess.run(["git", "status", "--porcelain", "-uall", "--", "knowledge/notes"], cwd=world, capture_output=True, text=True, check=True).stdout
    assert "?? knowledge/notes/probability/note-ev-canon.md" in status


def test_non_publish_proposal_rejects_publish_verb(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Private research.capture cannot be confirmed with `publish CODE`."""
    world, _ = _setup_world(mini_repo, tmp_path, monkeypatch)
    draft = {
        "statement": "Expected value weights outcomes by probabilities.",
        "evidence": [{
            "source_id": trm.SRC,
            "material_relpath": trm.BOOK,
            "evidence_type": "text-quote",
            "page_start": 1,
            "page_end": 1,
            "exact_quote": "Expected value weights outcomes by probabilities.",
        }],
    }
    _mock_turn(monkeypatch, "research.capture", draft)
    assert handle_chat(world, _request(world, "Save this finding to R1."), lambda: "/fake/codex") == 0
    code = _extract_yes_code(capsys.readouterr().out)
    assert handle_chat(world, _request(world, f"publish {code}", resume=True), lambda: "/fake/codex") == 0
    assert "not a canonical publication" in capsys.readouterr().out


def test_note_create_body_artifact_tamper_and_symlink_refused_before_apply(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Controller-owned body artifact tampering or symlink substitution refuses cleanly before Core writes."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    dest = world / "knowledge/notes/probability/note-tamper.md"

    # Case A: direct byte modification of body artifact.
    req_a = _request(world, "Publish canonical note-tamper.", chat_id="chat-tamper-a")
    _mock_turn(monkeypatch, "note.create", _sample_note_payload("note-tamper"))
    assert handle_chat(world, req_a, lambda: "/fake/codex") == 0
    out_a = capsys.readouterr().out
    code_a = _extract_publish_code(out_a)
    prop_id_a = obsidian_chat.load_map(state_dir, req_a).pending_proposal_id
    assert prop_id_a is not None
    body_path_a = state_dir / "proposals" / f"{prop_id_a}.body.md"
    body_path_a.write_text("# Tampered body\n", encoding="utf-8")

    assert handle_chat(world, _request(world, f"publish {code_a}", resume=True, chat_id="chat-tamper-a"), lambda: "/fake/codex") == 0
    assert "kept note body artifact changed" in capsys.readouterr().out
    assert load_proposal(state_dir, prop_id_a).state == "failed"
    assert not dest.exists()

    # Case B: symlink substitution of body artifact (even with identical bytes!).
    req_b = _request(world, "Publish canonical note-sym.", chat_id="chat-tamper-b")
    _mock_turn(monkeypatch, "note.create", _sample_note_payload("note-sym"))
    assert handle_chat(world, req_b, lambda: "/fake/codex") == 0
    out_b = capsys.readouterr().out
    code_b = _extract_publish_code(out_b)
    prop_id_b = obsidian_chat.load_map(state_dir, req_b).pending_proposal_id
    assert prop_id_b is not None
    body_path_b = state_dir / "proposals" / f"{prop_id_b}.body.md"
    secret = tmp_path / "secret.md"
    secret.write_bytes(body_path_b.read_bytes())
    body_path_b.unlink()
    body_path_b.symlink_to(secret)

    assert handle_chat(world, _request(world, f"publish {code_b}", resume=True, chat_id="chat-tamper-b"), lambda: "/fake/codex") == 0
    assert "kept note body artifact changed" in capsys.readouterr().out
    assert load_proposal(state_dir, prop_id_b).state == "failed"
    assert not (world / "knowledge/notes/probability/note-sym.md").exists()


def test_note_create_claim_refs_supersedes_staleness_and_recovery(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers claim_refs/supersedes preview, stale evidence/note refusal, and interrupted submit recovery."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)

    # Step 1: Publish upstream note-v1 with claim-v1.
    _mock_turn(monkeypatch, "note.create", _sample_note_payload("note-v1", claims=_sample_claims()))
    assert handle_chat(world, _request(world, "Publish canonical note-v1.", chat_id="chat-v1"), lambda: "/fake/codex") == 0
    code1 = _extract_publish_code(capsys.readouterr().out)
    assert handle_chat(world, _request(world, f"publish {code1}", resume=True, chat_id="chat-v1"), lambda: "/fake/codex") == 0
    capsys.readouterr()

    # Step 2: Draft note-v2 referencing claim-v1 and superseding note-v1, then taint evidence bytes.
    payload_v2 = _sample_note_payload(
        "note-v2",
        claims=_sample_claims(),
        claim_refs=[{"note_id": "note-v1", "claim_id": "claim-ev-definition", "relation": "synthesizes"}],
        supersedes=["note-v1"],
    )
    _mock_turn(monkeypatch, "note.create", payload_v2)
    assert handle_chat(world, _request(world, "Publish canonical note-v2.", chat_id="chat-v2"), lambda: "/fake/codex") == 0
    out_v2 = capsys.readouterr().out
    assert "Claim relationships (1):" in out_v2
    assert "synthesizes -> note-v1#claim-ev-definition" in out_v2
    assert "Supersedes: note-v1" in out_v2
    assert "Deprecates notes: knowledge/notes/probability/note-v1.md" in out_v2
    code2 = _extract_publish_code(out_v2)

    # Mutate underlying material PDF before publish confirmation -> admission refuses.
    pdf_path = world.parent / "materials" / trm.BOOK
    original_pdf = pdf_path.read_bytes()
    pdf_path.write_bytes(original_pdf + b"\n% modified\n")
    assert handle_chat(world, _request(world, f"publish {code2}", resume=True, chat_id="chat-v2"), lambda: "/fake/codex") == 0
    err_out = capsys.readouterr().out
    assert "mismatch" in err_out.lower() or "changed" in err_out.lower() or "sha" in err_out.lower()
    assert not (world / "knowledge/notes/probability/note-v2.md").exists()
    pdf_path.write_bytes(original_pdf)

    # Step 3: Upstream note change between check and publish triggers stale refusal.
    req_stale = _request(world, "Publish canonical note-v2 retry.", chat_id="chat-v2-stale")
    _mock_turn(monkeypatch, "note.create", payload_v2)
    assert handle_chat(world, req_stale, lambda: "/fake/codex") == 0
    code2_stale = _extract_publish_code(capsys.readouterr().out)
    v1_path = world / "knowledge/notes/probability/note-v1.md"
    v1_path.write_text(v1_path.read_text(encoding="utf-8") + "\nUpstream edited.\n", encoding="utf-8")
    assert handle_chat(world, _request(world, f"publish {code2_stale}", resume=True, chat_id="chat-v2-stale"), lambda: "/fake/codex") == 0
    capsys.readouterr()
    assert not (world / "knowledge/notes/probability/note-v2.md").exists()
    stale_prop_id = obsidian_chat.load_map(state_dir, req_stale).pending_proposal_id
    assert stale_prop_id is not None
    assert load_proposal(state_dir, stale_prop_id).state in {"stale", "failed"}

    # Step 4: Interrupted submit recovery + duplicate admission replay via reconcile_all.
    _mock_turn(monkeypatch, "note.create", _sample_note_payload("note-rec"))
    req_rec = _request(world, "Publish canonical note-rec.", chat_id="chat-rec")
    assert handle_chat(world, req_rec, lambda: "/fake/codex") == 0
    capsys.readouterr()
    rec_prop_id = obsidian_chat.load_map(state_dir, req_rec).pending_proposal_id
    assert rec_prop_id is not None
    prop = load_proposal(state_dir, rec_prop_id)
    assert prop is not None
    # Simulate crash while still in `approved` before Core runs.
    prop.save(state_dir, "approved")
    committed = reconcile_all(world, state_dir, req_rec.key)
    assert any(item.proposal_id == rec_prop_id and item.state == "committed" for item in committed)
    assert (world / "knowledge/notes/probability/note-rec.md").is_file()

    # Simulate Core committed earlier while controller died before recording committed -> idempotent replay recovers receipt.
    prop2 = load_proposal(state_dir, rec_prop_id)
    assert prop2 is not None
    saved_receipt = prop2.receipt
    prop2 = replace(prop2, receipt=None)
    prop2.save(state_dir, "submitting")
    reconciled = reconcile_all(world, state_dir, req_rec.key)
    assert any(
        item.proposal_id == rec_prop_id
        and item.state == "committed"
        and item.receipt is not None
        and saved_receipt is not None
        and item.receipt["transaction_id"] == saved_receipt["transaction_id"]
        and item.receipt["replayed"] is True
        for item in reconciled
    )

    # Also test handle_reply directly with saved state transitions no longer re-applies.
    prop3 = load_proposal(state_dir, rec_prop_id)
    assert prop3 is not None
    submit(world, state_dir, prop3)
    assert not handle_reply(world, state_dir, _request(world, "hello", resume=True, chat_id="chat-rec"), None)
