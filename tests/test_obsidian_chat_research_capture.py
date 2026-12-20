"""Tests for conversational private R1 research.capture approval and settlement (U2.2 / B-03 / B-04)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
import test_research_memory as trm
import yaml

from learning_os.adapters import obsidian_chat, obsidian_chat_proposals
from learning_os.adapters.obsidian_chat import ChatRequest, handle_chat, resolve_scope
from learning_os.adapters.obsidian_chat_core import ChatContext, Scope
from learning_os.adapters.obsidian_chat_proposals import (
    Proposal,
    _research_payload_sha256,
    check_and_seal,
    load_proposal,
    present,
    reconcile_all,
    submit,
    validate_proposal,
)
from learning_os.adapters.obsidian_chat_provider_gemini import GeminiProvider
from learning_os.store.materials.research_store import DELEGATION_RELPATH, ResearchStore
from learning_os.store.materials.research_view import materialize_view, open_view


def _setup_world(mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    world = trm._setup_world(mini_repo)
    cfg = world / ".codex" / "config.toml"
    cfg.parent.mkdir(mode=0o755, exist_ok=True)
    src = Path(__file__).resolve().parents[1] / ".codex" / "config.toml"
    cfg.write_bytes(src.read_bytes())
    subprocess.run(["git", "init", "-q", str(world)], check=True)
    state_dir = tmp_path / "chat-state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setenv("LEARNINGOS_CHAT_STATE_DIR", str(state_dir))
    monkeypatch.setattr(obsidian_chat, "projection_preflight", lambda *args: "")
    return world, state_dir


def _request(root: Path, message: str, *, resume: bool = False, chat_id: str = "chat-u22-cap") -> ChatRequest:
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
    proposal_payload: dict[str, object] | None,
    *,
    answer_markdown: str = "I drafted a private observation from the inspected page.",
    thread_id: str = "11111111-1111-4111-8111-111111111111",
) -> None:
    proposed = None if proposal_payload is None else {
        "capability": "research.capture",
        "payload_json": json.dumps(proposal_payload),
        "rationale": "Grounded observation with verified PDF anchor.",
    }
    response_json = json.dumps({"answer_markdown": answer_markdown, "proposal": proposed})

    def _fake_turn(root, cmd, env, prompt, stderr_path, cb, *, provider=None, recorder=None):  # type: ignore[no-untyped-def]
        del root, cmd, env, prompt
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text("", encoding="utf-8")
        if isinstance(provider, GeminiProvider):
            # Exercise the actual agy stream-json event parser before the common proposal path.
            events = (
                {"event": "init", "conversation_id": thread_id, "init": {}},
                {
                    "event": "result",
                    "result": {
                        "conversation_id": thread_id,
                        "status": "SUCCESS",
                        "structured_output": {"answer_markdown": answer_markdown, "proposal": proposed},
                    },
                },
            )
            read_fd, write_fd = os.pipe()
            with os.fdopen(write_fd, "wb") as stream:
                stream.write("".join(json.dumps(event) + "\n" for event in events).encode())
            assert recorder is not None
            with os.fdopen(read_fd, "rb", buffering=0) as stream:
                return 0, provider.read_events(stream, time.monotonic() + 2, cb, recorder)
        cb(thread_id)
        return 0, response_json

    monkeypatch.setattr(obsidian_chat, "run_session_turn", _fake_turn)


def _extract_code(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("Reply `yes ") and "` to apply" in line:
            return line.split("Reply `yes ", 1)[1].split("`", 1)[0]
    raise AssertionError(f"approval code not found in:\n{output}")


@pytest.mark.parametrize("provider_name", ["codex", "gemini"])
def test_research_capture_full_flow_provenance_and_u21_retrieval(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    provider_name: str,
) -> None:
    """Draft -> preflight -> non-truncated preview -> yes CODE -> R1 commit with agent+operator provenance -> U2.1 read."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    provider = None
    if provider_name == "gemini":
        provider = GeminiProvider()
        monkeypatch.setattr(provider, "build_env", lambda _b: {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
        monkeypatch.setattr(provider, "prepare_turn", lambda **_kw: (None, {}))
        monkeypatch.setattr(provider, "build_argv", lambda *args, **kwargs: ["/fake/agy"])

    def send(message: str, *, resume: bool = False) -> int:
        return handle_chat(
            world, _request(world, message, resume=resume),
            lambda: "/fake/provider", provider=provider,
        )

    draft = {
        "statement": "Expected value weights outcomes by probabilities with finite first moment.",
        "limitations": "Bounded synthetic excerpt; holds only on this finite discrete example.",
        "conditions": {"dataset": "Demo Set", "assumptions": ["finite outcomes"]},
        "concepts": ["concept-expected-value"],
        "evidence": [{
            "source_id": trm.SRC,
            "material_relpath": trm.BOOK,
            "evidence_type": "text-quote",
            "page_start": 1,
            "page_end": 1,
            "exact_quote": "Expected value weights outcomes by probabilities.",
        }],
    }
    _mock_turn(monkeypatch, draft)
    assert send("Save this observation.") == 0
    out1 = capsys.readouterr().out
    code1 = _extract_code(out1)

    # Preflight + presentation leave zero R1 writes and zero repo writes.
    assert not ResearchStore(world).exists()
    assert "Private research memory (R1; remains unpromoted and unchecked)" in out1
    assert "Expected value weights outcomes by probabilities." in out1
    assert f"agent-drafted (obsidian-chat:{provider_name}), operator-approved" in out1

    # Dropping with `no` leaves R1 store absent.
    assert send("no", resume=True) == 0
    assert "Dropped the checked change." in capsys.readouterr().out
    assert not ResearchStore(world).exists()

    # Re-draft and confirm with `yes CODE`.
    assert send("Save this observation again.", resume=True) == 0
    out2 = capsys.readouterr().out
    code2 = _extract_code(out2)

    # Wrong confirmation verb must refuse without writing R1.
    assert send(f"apply {code2}", resume=True) == 0
    assert "needs its code" in capsys.readouterr().out
    assert not ResearchStore(world).exists()

    assert send("yes", resume=True) == 0
    assert "needs its code" in capsys.readouterr().out
    assert not ResearchStore(world).exists()

    # Exact `yes CODE` commits to R1.
    assert send(f"yes {code2}", resume=True) == 0
    out3 = capsys.readouterr().out
    assert "Applied the checked change (private R1 observation obs-" in out3
    _ = code1

    store = ResearchStore(world)
    with store.locked(create=False, shared=True, recover=False) as present:
        assert present
        obs_list, _, life_by_obs, _ = store.scan_observations()
        assert len(obs_list) == 1
        obs = obs_list[0]
        obs_id = str(obs["observation_id"])
        assert obs["caller_metadata"]["agent_label"] == f"obsidian-chat:{provider_name}"
        assert "operator-approved" in str(obs["caller_metadata"]["task_ref"])
        assert len(life_by_obs[obs_id]) == 1
        evt = life_by_obs[obs_id][0]
        assert evt["actor_kind"] == "agent"
        assert evt["note"] == "agent-drafted, operator-approved"
        assert store.count_occurrences(obs_id) == 1

        chat_map = obsidian_chat.load_map(state_dir, _request(world, ""))
        assert chat_map is not None and chat_map.pending_proposal_id is not None
        prop = load_proposal(state_dir, chat_map.pending_proposal_id)
        assert prop is not None and prop.state == "committed"
        stored_idem = store.read_idempotency(prop.key)
        assert stored_idem is not None
        assert stored_idem["payload_sha256"] == _research_payload_sha256(prop.payload)

    # Re-approving exact same reply reports already applied with zero extra occurrence.
    assert send(f"yes {code2}", resume=True) == 0
    assert "already applied" in capsys.readouterr().out
    with store.locked(create=False, shared=True, recover=False):
        assert store.count_occurrences(obs_id) == 1

    # Immediately retrievable via U2.1 turn research view!
    leaf = state_dir / "research-view" / "chat-test" / "turn-0123456789abcdef0123456789abcdef"
    leaf.parent.parent.mkdir(mode=0o700, exist_ok=True)
    leaf.parent.mkdir(mode=0o700, exist_ok=True)
    view = materialize_view(world, leaf)
    assert view.state == "available" and view.observations == 1
    monkeypatch.setenv("LOS_RESEARCH_VIEW", str(leaf))
    opened = open_view(world)
    assert opened is not None and opened.state == "available"


def test_preflight_validation_stale_material_and_no_preview_truncation(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Bad quote, spoofed keys, conflicting workspace, changed material digest refuse; long previews are never truncated."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    scope = Scope("none", source="default", workspace_id=trm.WS_DELEGATED)

    # 1. Spoofed caller_metadata / forbidden key / @file refused
    for bad_payload in (
        {"statement": "X", "caller_metadata": {"agent_label": "human"}, "evidence": [{"source_id": trm.SRC, "material_relpath": trm.BOOK, "evidence_type": "text-quote", "page_start": 1, "page_end": 1, "exact_quote": "Expected value weights outcomes by probabilities."}]},
        {"statement": "X", "record_sha256": "0" * 64, "evidence": [{"source_id": trm.SRC, "material_relpath": trm.BOOK, "evidence_type": "text-quote", "page_start": 1, "page_end": 1, "exact_quote": "Expected value weights outcomes by probabilities."}]},
        {"statement": "X", "evidence": [{"source_id": trm.SRC, "material_relpath": "@" + trm.BOOK, "evidence_type": "text-quote", "page_start": 1, "page_end": 1, "exact_quote": "Expected value weights outcomes by probabilities."}]},
        {"workspace_id": trm.WS_OTHER, "statement": "X", "evidence": [{"source_id": trm.SRC, "material_relpath": trm.BOOK, "evidence_type": "text-quote", "page_start": 1, "page_end": 1, "exact_quote": "Expected value weights outcomes by probabilities."}]},
    ):
        with pytest.raises(obsidian_chat_proposals.ChatRefusal):
            validate_proposal(
                world,
                {"capability": "research.capture", "payload_json": json.dumps(bad_payload)},
                scope,
                "Save",
            )

    # 2. Quote mismatch refuses cleanly in preflight with same reason as admission
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="exact quote does not appear"):
        validate_proposal(
            world,
            {
                "capability": "research.capture",
                "payload_json": json.dumps({
                    "statement": "Bad quote claim.",
                    "evidence": [{
                        "source_id": trm.SRC,
                        "material_relpath": trm.BOOK,
                        "evidence_type": "text-quote",
                        "page_start": 1,
                        "page_end": 1,
                        "exact_quote": "Not present anywhere on page one.",
                    }],
                }),
            },
            scope,
            "Save",
        )
    assert not ResearchStore(world).exists()

    # 3. Material changed between approval preview (`yes CODE`) and submission refuses at admission!
    _mock_turn(monkeypatch, {
        "statement": "Pinned material statement.",
        "evidence": [{
            "source_id": trm.SRC,
            "material_relpath": trm.BOOK,
            "evidence_type": "text-quote",
            "page_start": 1,
            "page_end": 1,
            "exact_quote": "Expected value weights outcomes by probabilities.",
        }],
    })
    assert handle_chat(world, _request(world, "Save pinned."), lambda: "/fake/codex") == 0
    code = _extract_code(capsys.readouterr().out)

    book_path = world.parent / "materials" / trm.BOOK
    orig_book = book_path.read_bytes()
    book_path.write_bytes(orig_book + b"\n% mutated bytes after approval\n")
    try:
        assert handle_chat(world, _request(world, f"yes {code}", resume=True), lambda: "/fake/codex") == 0
        reply_out = capsys.readouterr().out
        assert "material digest mismatch" in reply_out
    finally:
        book_path.write_bytes(orig_book)
    assert not ResearchStore(world).exists()

    # 4. Batch of 10 items (> 80 rendered lines) must NOT be truncated!
    batch_items = [
        {
            "statement": f"Long batch statement {i}: Expected value weights outcomes accurately.",
            "limitations": f"Limitation note line for item {i}.",
            "conditions": {"dataset": f"ds-{i}", "notes": "complete visibility"},
            "evidence": [{
                "source_id": trm.SRC,
                "material_relpath": trm.BOOK,
                "evidence_type": "text-quote",
                "page_start": 1,
                "page_end": 1,
                "exact_quote": "Expected value weights outcomes by probabilities.",
            }],
        }
        for i in range(10)
    ]
    validated = validate_proposal(
        world,
        {"capability": "research.capture", "payload_json": json.dumps({"items": batch_items})},
        scope,
        "Save batch",
    )
    chat = obsidian_chat.load_map(state_dir, _request(world, ""))
    assert chat is not None
    prop, preview = check_and_seal(world, state_dir, _request(world, "Save batch", resume=True), chat, validated)
    assert len(preview.splitlines()) > 78
    assert "more lines" not in preview
    assert "Item 10:" in preview
    assert prop.state == "checked"


def test_four_interruption_points_delegation_change_and_corrupt_journal_settlement(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Covers Points 1-4, revoked delegation after commit/journal, corrupt journal uncertainty, and exact replay."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    scope = Scope("none", source="default", workspace_id=trm.WS_DELEGATED)
    req1 = _request(world, "Capture crash case", chat_id="chat-interrupt-1")

    def _prepare_presented(statement: str, req: ChatRequest, turn: int) -> Proposal:
        validated = validate_proposal(
            world,
            {
                "capability": "research.capture",
                "payload_json": json.dumps({
                    "statement": statement,
                    "evidence": [{
                        "source_id": trm.SRC,
                        "material_relpath": trm.BOOK,
                        "evidence_type": "text-quote",
                        "page_start": 1,
                        "page_end": 1,
                        "exact_quote": "Expected value weights outcomes by probabilities.",
                    }],
                }),
            },
            scope,
            req.user_message,
        )
        chat = obsidian_chat.ChatMap(
            vault_path=str(world),
            chat_id=req.chat_id,
            state="ready",
            created_at=obsidian_chat.utc_now(),
            updated_at=obsidian_chat.utc_now(),
            thread_id="11111111-1111-4111-8111-111111111111",
            turns=turn,
        )
        prop, preview = check_and_seal(world, state_dir, req, chat, validated)
        present(state_dir, prop, preview)
        capsys.readouterr()
        return prop

    # Interruption Point 1: crashed right after `approved` saved before submit() ran.
    prop1 = _prepare_presented("Point 1 statement.", req1, 1)
    r1_sha1 = _research_payload_sha256(prop1.payload)
    prop1.save(state_dir, "approved")
    assert ResearchStore(world).settlement_state(prop1.key, r1_sha1)["settlement"] == "not-committed"
    committed1 = reconcile_all(world, state_dir, req1.key)
    assert len(committed1) == 1 and committed1[0].proposal_id == prop1.proposal_id
    assert ResearchStore(world).settlement_state(prop1.key, r1_sha1)["settlement"] == "committed"

    # Interruption Point 2: R1 wrote pending .journal (applied=0) before apply completed, then delegation suspended!
    req2 = _request(world, "Point 2 capture", chat_id="chat-interrupt-2")
    prop2 = _prepare_presented("Point 2 pending journal statement.", req2, 1)
    r1_sha2 = _research_payload_sha256(prop2.payload)
    draft2 = json.loads(prop2.file(state_dir, "payload").read_bytes())
    trm._crash_capture(world, monkeypatch, draft2, key=prop2.key, session="chat-interrupt-2", applied=0)
    prop2.save(state_dir, "submitting")

    store = ResearchStore(world)
    st_pending = store.settlement_state(prop2.key, r1_sha2)
    assert st_pending["settlement"] == "committed-pending-recovery"

    # Suspend delegation -> reconcile_all fails to apply, MUST preserve unsettled state (neither committed nor failed)!
    del_path = world / DELEGATION_RELPATH
    orig_del = del_path.read_bytes()
    del_data = yaml.safe_load(orig_del.decode("utf-8"))
    del_data["status"] = "suspended"
    del_path.write_text(yaml.safe_dump(del_data, sort_keys=False), encoding="utf-8")
    try:
        assert reconcile_all(world, state_dir, req2.key) == []
        mid_prop2 = load_proposal(state_dir, prop2.proposal_id)
        assert mid_prop2 is not None and mid_prop2.state == "submitting"
        assert store.settlement_state(prop2.key, r1_sha2)["settlement"] == "committed-pending-recovery"
    finally:
        del_path.write_bytes(orig_del)

    # Restore delegation -> reconcile_all recovers pending journal & replays exact idempotent result with 1 obs!
    committed2 = reconcile_all(world, state_dir, req2.key)
    assert len(committed2) == 1 and committed2[0].proposal_id == prop2.proposal_id
    assert committed2[0].receipt is not None and committed2[0].receipt.get("replayed") is True
    assert store.settlement_state(prop2.key, r1_sha2)["settlement"] == "committed"
    with store.locked(create=False, shared=True, recover=False):
        obs_list2, _, _, _ = store.scan_observations()
        p2_matches = [o for o in obs_list2 if o["statement"] == "Point 2 pending journal statement."]
        assert len(p2_matches) == 1
        assert store.count_occurrences(str(p2_matches[0]["observation_id"])) == 1

    # Conflict check on settlement_state
    assert store.settlement_state(prop2.key, "0" * 64)["settlement"] == "conflict"

    # Interruption Point 3: R1 committed BEFORE proposal transitioned to `committed`, then delegation revoked!
    req3 = _request(world, "Point 3 capture", chat_id="chat-interrupt-3")
    prop3 = _prepare_presented("Point 3 committed then revoked.", req3, 1)
    trm._ok(trm._los(world, "research-capture", "--draft", str(prop3.file(state_dir, "payload")), "--idempotency-key", prop3.key, "--json"))
    prop3.save(state_dir, "submitting")
    del_path.write_text(yaml.safe_dump(del_data, sort_keys=False), encoding="utf-8")
    try:
        committed3 = reconcile_all(world, state_dir, req3.key)
        assert len(committed3) == 1 and committed3[0].proposal_id == prop3.proposal_id
        loaded3 = load_proposal(state_dir, prop3.proposal_id)
        assert loaded3 is not None and loaded3.state == "committed" and loaded3.receipt is not None
    finally:
        del_path.write_bytes(orig_del)

    # Corrupt pending journal -> settlement_state MUST report 'uncertain', never committed or not-committed!
    bad_journal = store.root / ".journal" / "corrupt-0001.json"
    bad_journal.parent.mkdir(mode=0o700, exist_ok=True)
    bad_journal.write_bytes(b"{not-valid-json")
    try:
        uncertain = store.settlement_state("never-seen-key-0001", "f" * 64)
        assert uncertain["settlement"] == "uncertain"
    finally:
        bad_journal.unlink()


def test_capture_two_delegated_workspaces_and_settlement_before_draft_validation(
    mini_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """U2-F01 + U2-F04: two-workspace capture authority and settlement-first retry recovery."""
    world, state_dir = _setup_world(mini_repo, tmp_path, monkeypatch)
    del_path = world / DELEGATION_RELPATH
    orig_del = del_path.read_bytes()
    del_data = yaml.safe_load(orig_del.decode("utf-8"))
    del_data["allowed_workspaces"] = [trm.WS_DELEGATED, trm.WS_OTHER]
    del_path.write_text(yaml.safe_dump(del_data, sort_keys=False), encoding="utf-8")

    quote = {
        "source_id": trm.SRC,
        "material_relpath": trm.BOOK,
        "evidence_type": "text-quote",
        "page_start": 1,
        "page_end": 1,
        "exact_quote": "Expected value weights outcomes by probabilities.",
    }

    # --- U2-F01: two delegated workspaces ---
    # 1. Unresolved scope refuses with explicit scope guidance.
    s_unres = resolve_scope(world, None, "Save this observation.")
    assert s_unres.workspace_id is None
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="work/active/<workspace-id>/"):
        validate_proposal(
            world,
            {"capability": "research.capture", "payload_json": json.dumps({"statement": "S", "evidence": [quote]})},
            s_unres,
            "Save this observation.",
        )

    # 2. Model-only workspace selection when effective_ws is None MUST still refuse!
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="Multiple research workspaces"):
        validate_proposal(
            world,
            {
                "capability": "research.capture",
                "payload_json": json.dumps({"workspace_id": trm.WS_DELEGATED, "statement": "S", "evidence": [quote]}),
            },
            Scope("none", source="default", workspace_id=None),
            "Save this observation.",
        )

    # 3. Conflicting scopes refuse.
    s_conf = resolve_scope(world, None, f"Save between {trm.WS_DELEGATED} and {trm.WS_OTHER}")
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="Multiple research workspaces"):
        validate_proposal(
            world,
            {"capability": "research.capture", "payload_json": json.dumps({"statement": "S", "evidence": [quote]})},
            s_conf,
            f"Save between {trm.WS_DELEGATED} and {trm.WS_OTHER}",
        )
    s_explicit = resolve_scope(world, None, f"Save in {trm.WS_DELEGATED}")
    with pytest.raises(obsidian_chat_proposals.ChatRefusal, match="different workspace"):
        validate_proposal(
            world,
            {"capability": "research.capture", "payload_json": json.dumps({"workspace_id": trm.WS_OTHER, "statement": "S", "evidence": [quote]})},
            s_explicit,
            f"Save in {trm.WS_DELEGATED}",
        )

    # 4. Explicit workspace scope admits capture cleanly.
    v_explicit = validate_proposal(
        world,
        {"capability": "research.capture", "payload_json": json.dumps({"statement": "Scoped capture.", "evidence": [quote]})},
        s_explicit,
        f"Save in {trm.WS_DELEGATED}",
    )
    assert v_explicit.capability == "research.capture"

    # 5. Single-workspace delegation restored -> fallback preserved even when Scope.workspace_id is None.
    del_path.write_bytes(orig_del)
    v_fallback = validate_proposal(
        world,
        {"capability": "research.capture", "payload_json": json.dumps({"statement": "Fallback capture.", "evidence": [quote]})},
        Scope("none", source="default", workspace_id=None),
        "Save this observation.",
    )
    assert v_fallback.capability == "research.capture"

    # --- U2-F04: settlement before draft validation ---
    # 6. Already committed capture followed by missing AND tampered/0644 draft settles `committed`.
    _mock_turn(monkeypatch, {"statement": "Committed then damaged draft.", "evidence": [quote]})
    req_c = _request(world, "Capture committed damage.", chat_id="chat-f04-c")
    assert handle_chat(world, req_c, lambda: "/fake/codex") == 0
    code_c = _extract_code(capsys.readouterr().out)
    pid_c = obsidian_chat.load_map(state_dir, req_c).pending_proposal_id
    assert pid_c is not None
    assert handle_chat(world, _request(world, f"yes {code_c}", resume=True, chat_id="chat-f04-c"), lambda: "/fake/codex") == 0
    capsys.readouterr()
    prop_c = load_proposal(state_dir, pid_c)
    assert prop_c is not None and prop_c.state == "committed" and prop_c.receipt is not None
    assert not prop_c.file(state_dir, "payload").exists()

    # Replay crash while in `submitting` with missing draft, then with tampered 0644 draft.
    prop_missing = replace(prop_c, receipt=None)
    prop_missing.save(state_dir, "submitting")
    reconciled_m = reconcile_all(world, state_dir, req_c.key)
    assert any(p.proposal_id == pid_c and p.state == "committed" and p.receipt is not None for p in reconciled_m)

    draft_c = prop_c.file(state_dir, "payload")
    draft_c.write_bytes(b'{"tampered": true}')
    os.chmod(draft_c, 0o644)
    prop_tampered = replace(load_proposal(state_dir, pid_c), receipt=None)
    prop_tampered.save(state_dir, "submitting")
    submit(world, state_dir, prop_tampered)
    loaded_c = load_proposal(state_dir, pid_c)
    assert loaded_c is not None and loaded_c.state == "committed" and loaded_c.receipt is not None
    assert loaded_c.receipt.get("replayed") is True
    assert not draft_c.exists()

    # Exact replay confirms single occurrence in R1.
    store = ResearchStore(world)
    obs_id_c = str(loaded_c.receipt["observation_id"])
    with store.locked(create=False, shared=True, recover=False):
        assert store.count_occurrences(obs_id_c) == 1

    # 7. Unresolved committed-pending-recovery followed by missing/insecure draft preserves uncertainty (not `failed`).
    req_p = _request(world, "Capture pending bad draft.", chat_id="chat-f04-p")
    _mock_turn(monkeypatch, {"statement": "Pending journal damaged draft.", "evidence": [quote]})
    assert handle_chat(world, req_p, lambda: "/fake/codex") == 0
    capsys.readouterr()
    pid_p = obsidian_chat.load_map(state_dir, req_p).pending_proposal_id
    assert pid_p is not None
    prop_p = load_proposal(state_dir, pid_p)
    assert prop_p is not None
    draft_p_bytes = prop_p.file(state_dir, "payload").read_bytes()
    trm._crash_capture(world, monkeypatch, json.loads(draft_p_bytes), key=prop_p.key, session="chat-f04-p", applied=0)
    prop_p.save(state_dir, "submitting")

    # Damage draft (unlink + bad perms rewrite): must NOT transition to failed!
    prop_p.file(state_dir, "payload").unlink()
    reconcile_all(world, state_dir, req_p.key)
    mid_p1 = load_proposal(state_dir, pid_p)
    assert mid_p1 is not None and mid_p1.state == "submitting"

    prop_p.file(state_dir, "payload").write_bytes(draft_p_bytes)
    os.chmod(prop_p.file(state_dir, "payload"), 0o644)
    submit(world, state_dir, mid_p1)
    mid_p2 = load_proposal(state_dir, pid_p)
    assert mid_p2 is not None and mid_p2.state == "submitting"

    # Restore valid 0600 draft -> pending journal recovers & settles `committed` cleanly!
    os.chmod(prop_p.file(state_dir, "payload"), 0o600)
    reconciled_p = reconcile_all(world, state_dir, req_p.key)
    assert any(p.proposal_id == pid_p and p.state == "committed" and p.receipt is not None for p in reconciled_p)
    assert not prop_p.file(state_dir, "payload").exists()

    # 8. Uncertain settlement (corrupt .journal) + missing draft preserves uncertainty without failing.
    req_u = _request(world, "Capture uncertain case.", chat_id="chat-f04-u")
    _mock_turn(monkeypatch, {"statement": "Uncertain journal missing draft.", "evidence": [quote]})
    assert handle_chat(world, req_u, lambda: "/fake/codex") == 0
    capsys.readouterr()
    pid_u = obsidian_chat.load_map(state_dir, req_u).pending_proposal_id
    assert pid_u is not None
    prop_u = load_proposal(state_dir, pid_u)
    assert prop_u is not None
    prop_u.save(state_dir, "approved")
    prop_u.file(state_dir, "payload").unlink()
    bad_journal = store.root / ".journal" / "corrupt-f04.json"
    bad_journal.parent.mkdir(mode=0o700, exist_ok=True)
    bad_journal.write_bytes(b"{corrupt")
    try:
        submit(world, state_dir, prop_u)
        loaded_u = load_proposal(state_dir, pid_u)
        assert loaded_u is not None and loaded_u.state == "approved"
    finally:
        bad_journal.unlink()
