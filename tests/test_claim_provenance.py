"""Canonical claim provenance (R2) acceptance suite.

Builds on the R1 synthetic world (`test_research_memory._setup_world`): a
fixture book and a synthetic MLE-STAR page 11 under a sibling ``materials/``
tree, inventoried in the materials manifest. Every write goes through the
real CLI and gateway; nothing here touches a live vault.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from gateway_helpers import (
    approved_v2_cli,
    approved_v2_envelope,
    file_sha256,
    run_v2_capability,
)
from repo_builders import LOS, write_minimal_pdf
from test_research_memory import (
    BOOK,
    MLE_PDF,
    OTHER_BOOK,
    SRC,
    WS_DELEGATED,
    WS_OTHER,
    _los,
    _ok,
    _quote_item,
    _setup_world,
)

from learning_os.domain import note_claims as claim_rules
from learning_os.domain.validation import REQUIRED_WORKSPACE_SECTIONS
from learning_os.store.contracts.gateway import intent_sha256
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.fingerprint import canonical_fingerprint
from learning_os.store.revisions import artifact_revision

ROOT = Path(__file__).resolve().parents[1]
NOTE_ID = "note-claims-demo"
NOTE_PATH = f"knowledge/notes/mathematics/{NOTE_ID}.md"


@pytest.fixture
def world(mini_repo: Path) -> Path:
    root = _setup_world(mini_repo)
    # R1's synthetic workspaces never meet a canonical write; R2 writes notes,
    # so they carry the sections canonical validation requires.
    for context in sorted((root / "work" / "active").glob("*/CONTEXT.md")):
        text = context.read_text(encoding="utf-8").rstrip("\n")
        sections = "".join(f"\n\n## {heading}\n\nSynthetic {heading.lower()}."
                           for heading in REQUIRED_WORKSPACE_SECTIONS
                           if f"## {heading}" not in text)
        context.write_text(text + sections + "\n", encoding="utf-8")
    return root


def _sha(world: Path, relpath: str) -> str:
    return hashlib.sha256((world.parent / "materials" / relpath).read_bytes()).hexdigest()


def _binding(world: Path, relpath: str = BOOK, *, origins: list[str] | None = None,
             start: int = 1, end: int = 1) -> dict[str, object]:
    digest = _sha(world, relpath)
    binding: dict[str, object] = {
        "resolution": "resolved", "source_id": SRC, "material": relpath,
        "recorded_source_digest": digest, "live_source_digest": digest,
        "inspected_range": {"start": start, "end": end},
    }
    if origins:
        binding["research_origins"] = [{"observation_id": obs} for obs in origins]
    return binding


def _draft_note(world: Path, claims: list[dict[str, object]], *, note_id: str = NOTE_ID,
                origins: list[str] | None = None, relpath: str = BOOK,
                start: int = 1, end: int = 1) -> dict[str, object]:
    return {
        "id": note_id, "title": f"Analysis {note_id}",
        "path": f"knowledge/notes/mathematics/{note_id}.md",
        "binding": _binding(world, relpath, origins=origins, start=start, end=end),
        "body": f"# {note_id}\n\nWhat the passage says, in my words.\n",
        "claims": claims,
    }


def _prepare(world: Path, tmp: Path, notes: list[dict[str, object]], tag: str):
    drafts = tmp / f"drafts-{tag}.json"
    drafts.write_text(json.dumps({"notes": notes}), encoding="utf-8")
    out = tmp / f"staging-{tag}"
    return subprocess.run(
        [sys.executable, str(LOS), "--root", str(world), "note-analysis-prepare",
         "--drafts", str(drafts), "--out", str(out)],
        capture_output=True, text=True, timeout=120), out


def _promote(world: Path, tmp: Path, notes: list[dict[str, object]], tag: str) -> dict:
    prepared, out = _prepare(world, tmp, notes, tag)
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    submitted = run_v2_capability(world, envelope)
    assert submitted.returncode == 0, submitted.stdout + submitted.stderr
    return envelope


def _capture(world: Path, item: dict[str, object] | None = None) -> str:
    res = _ok(_los(world, "research-capture", "--record-json",
                   json.dumps(item or _quote_item()), "--json"))
    return str(res["observation_id"])


def _capture_in(world: Path, workspace: str, statement: str) -> str:
    """Capture one observation in a workspace outside the fixed delegation."""
    path = world / "system/contracts/delegations/research-observer.yaml"
    original = path.read_text(encoding="utf-8")
    delegation = yaml.safe_load(original)
    path.write_text(yaml.safe_dump(
        dict(delegation, allowed_workspaces=[WS_DELEGATED, workspace]),
        sort_keys=False), encoding="utf-8")
    try:
        return _capture(world, _quote_item(
            workspace_id=workspace, statement=statement))
    finally:
        path.write_text(original, encoding="utf-8")


def _note_meta(world: Path, note_id: str = NOTE_ID) -> tuple[dict, str]:
    raw = (world / f"knowledge/notes/mathematics/{note_id}.md").read_text(encoding="utf-8")
    _, front, body = raw.split("---\n", 2)
    return yaml.safe_load(front), body


def _check(world: Path, *args: str) -> dict:
    data = _ok(_los(world, "claim-check", *args, "--json"))
    validate_contract(ROOT, "claim-check.schema.json", data)
    return data


def _review(world: Path, note_id: str, claim: dict, verdict: str, key: str, *,
            channel: str = "ui", extra: dict | None = None, ingress: str | None = None):
    payload = {
        "note_id": note_id,
        "expected_note_revision": artifact_revision(world, note_id),
        "claim_id": claim["claim_id"],
        "expected_claim_sha256": f"sha256:{claim['claim_sha256']}",
        "expected_evidence_digests": claim_rules.evidence_digests(claim),
        "support_verdict": verdict,
        **(extra or {}),
    }
    envelope = approved_v2_envelope(
        world, capability="claim.review.record", payload=payload,
        artifact_ids=[note_id], idempotency_key=key)
    envelope["approval"]["kind"] = "direct-user-gesture"
    envelope["channel"] = channel
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    return run_v2_capability(world, envelope, ingress_command=ingress)


def _claim(world: Path, claim_id: str, note_id: str = NOTE_ID) -> dict:
    meta, _ = _note_meta(world, note_id)
    return next(c for c in meta["claims"] if c["claim_id"] == claim_id)


def _tree_bytes(*roots: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                out[str(path)] = path.read_bytes()
    return out


# ---------------------------------------------------------------------------
# W1: promotion of a private observation into a canonical reference claim
# ---------------------------------------------------------------------------


def test_r2_w01_promotion_from_research_capture_pins_origins_and_claims(world, tmp_path):
    obs = _capture(world)
    before = canonical_fingerprint(world)
    prepared, _ = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}],
        origins=[obs])], "w01-dry")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    assert canonical_fingerprint(world) == before
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}],
        origins=[obs])], "w01")

    meta, body = _note_meta(world)
    [claim] = meta["claims"]
    assert claim["statement"] == "Expected value weights outcome values by probabilities."
    assert claim["origin"]["relation"] == "preserves"
    assert claim["assessments"] == []
    assert meta["semantic_review"] == "unreviewed"
    origin = meta["material_analysis"]["research_origins"][0]
    assert origin["observation_id"] == obs
    assert claim["evidence_anchors"][0]["anchor_id"] == origin["anchor_ids"][0]
    # The statement exists once, rendered from the structured claim.
    assert body.count(claim["statement"]) == 1
    assert claim_rules.claim_problems(meta, body) == []
    assert claim["claim_sha256"] == claim_rules.claim_digest(claim)

    check = _check(world, "--note", NOTE_ID)
    [row] = check["claims"]
    assert row["status"]["anchor_verification"] == "text-matched"
    assert row["status"]["material_freshness"] == "current"
    assert row["status"]["scientific_support"] == "unchecked"
    assert row["status"]["assessor_kind"] == "none"
    inspect = _ok(_los(world, "research-inspect", obs, "--json"))
    assert inspect["canonical_status"] == "promoted"
    assert inspect["promoted_note_ids"] == [NOTE_ID]


# ---------------------------------------------------------------------------
# Helpers for editable (synthesis) notes and reviews
# ---------------------------------------------------------------------------


def _draft_check(world: Path, tmp: Path, data: dict, tag: str) -> dict:
    path = tmp / f"claim-draft-{tag}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return _check(world, "--draft", str(path))["draft"]


def _create_note(world: Path, tmp: Path, note_id: str, claims: list[dict] | None = None,
                 claim_refs: list[dict] | None = None, *, role: str = "synthesis",
                 key: str | None = None, body_prefix: str = "") -> subprocess.CompletedProcess:
    body = f"# {note_id}\n\n{body_prefix}"
    if claims:
        draft = _draft_check(world, tmp, {"role": role, "claims": claims}, note_id)
        assert draft["admissible"], draft
        body += draft["rendered_markdown"] + "\n"
    body_file = tmp / f"body-{note_id}.md"
    body_file.write_text(body, encoding="utf-8")
    note: dict[str, object] = {"id": note_id, "title": f"Note {note_id}", "role": role,
                               "path": f"knowledge/notes/mathematics/{note_id}.md"}
    if claims is not None:
        note["claims"] = claims
    if claim_refs is not None:
        note["claim_refs"] = claim_refs
    return approved_v2_cli(
        world, "note-create", "--note", json.dumps(note), "--body-file", str(body_file),
        "--body-file-sha256", file_sha256(body_file),
        artifact_ids=[note_id], idempotency_key=key or f"create-{note_id}")


def _revise(world: Path, tmp: Path, note_id: str, meta: dict, body: str, key: str):
    path = tmp / f"revise-{key}.md"
    path.write_text("---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
                    + "---\n" + body, encoding="utf-8")
    return approved_v2_cli(
        world, "note-revise", note_id, "--file", str(path), "--file-sha256",
        file_sha256(path), "--approve", artifact_ids=[note_id], idempotency_key=key)


def _error(proc: subprocess.CompletedProcess) -> dict:
    assert proc.returncode != 0, proc.stdout
    return json.loads(proc.stdout)["error"]


def _quote_evidence(quote: str = "Expected value weights outcomes by probabilities.",
                    relpath: str = BOOK, page: int = 1, source_id: str = SRC) -> dict:
    return {"source_id": source_id, "material_relpath": relpath,
            "evidence_type": "text-quote", "page_start": page, "page_end": page,
            "exact_quote": quote}


def _two_claim_reference(world: Path, tmp: Path) -> str:
    obs = _capture(world)
    _promote(world, tmp, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}},
        {"claim_id": "claim-ev-baseline",
         "statement": "The demo study reports a baseline.",
         "evidence": [_quote_evidence("Demo study baseline.")]},
    ], origins=[obs])], "two")
    return obs


# ---------------------------------------------------------------------------
# R2-F01: sequential reviews stay applicable; an edit invalidates only its claim
# ---------------------------------------------------------------------------


def test_r2_w21_sequential_reviews_stay_applicable(world, tmp_path):
    _two_claim_reference(world, tmp_path)
    frozen = (world / NOTE_PATH).read_bytes()
    first = _review(world, NOTE_ID, _claim(world, "claim-ev-weights"), "supports", "rev-1")
    assert first.returncode == 0, first.stdout + first.stderr
    rev_after_first = artifact_revision(world, NOTE_ID)
    second = _review(world, NOTE_ID, _claim(world, "claim-ev-baseline"), "partially-supports",
                     "rev-2", extra={"note_semantic_review": "user-reviewed",
                                     "rationale": "Only the word baseline is quoted."})
    assert second.returncode == 0, second.stdout + second.stderr
    assert artifact_revision(world, NOTE_ID) == rev_after_first + 1

    meta, body = _note_meta(world)
    assert meta["semantic_review"] == "user-reviewed"
    # The frozen body bytes are exactly the admitted ones.
    size = meta["material_analysis"]["frozen_input_bytes"]
    assert (world / NOTE_PATH).read_bytes()[-size:] == frozen[-size:]
    for claim in meta["claims"]:
        [item] = claim["assessments"]
        assert claim_rules.assessment_applicable(item, claim)
    check = _check(world, "--note", NOTE_ID)
    supports = {row["claim_id"]: (row["status"]["scientific_support"],
                                  row["status"]["assessor_kind"]) for row in check["claims"]}
    assert supports == {"claim-ev-weights": ("supports", "human"),
                        "claim-ev-baseline": ("partially-supports", "human")}
    assert all(row["status"]["semantic_review"] == "user-reviewed" for row in check["claims"])
    assert all(not row["status"]["stale_assessment_ids"] for row in check["claims"])


def test_r2_w21_editing_one_claim_invalidates_only_its_judgment(world, tmp_path):
    claims = [
        {"claim_id": "claim-one", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence()]},
        {"claim_id": "claim-two", "statement": "The demo study has a baseline.",
         "evidence": [_quote_evidence("Demo study baseline.")]},
    ]
    created = _create_note(world, tmp_path, "note-claims-editable", claims)
    assert created.returncode == 0, created.stdout + created.stderr
    for index, claim_id in enumerate(("claim-one", "claim-two")):
        reviewed = _review(world, "note-claims-editable",
                           _claim(world, claim_id, "note-claims-editable"),
                           "supports", f"edit-rev-{index}")
        assert reviewed.returncode == 0, reviewed.stdout + reviewed.stderr
    prior_revision = artifact_revision(world, "note-claims-editable")
    prior_claim = _claim(world, "claim-one", "note-claims-editable")
    meta, body = _note_meta(world, "note-claims-editable")
    old = "Expected value weights outcomes."
    new = "Expected value weights each outcome by its probability."
    meta["claims"][0]["statement"] = new
    meta["claims"][0]["claim_sha256"] = claim_rules.claim_digest(meta["claims"][0])
    revised = _revise(world, tmp_path, "note-claims-editable", meta,
                      body.replace(old, new), "edit-statement")
    assert revised.returncode == 0, revised.stdout + revised.stderr
    stale_review = _review(world, "note-claims-editable", prior_claim, "supports", "pre-edit-review",
                           extra={"expected_note_revision": prior_revision})
    assert "is at revision" in _error(stale_review)["message"]
    stale_digest = _review(world, "note-claims-editable", prior_claim, "supports", "pre-edit-digest")
    assert "the claim changed since it was shown" in _error(stale_digest)["message"]
    rows = {row["claim_id"]: row["status"]
            for row in _check(world, "--note", "note-claims-editable")["claims"]}
    assert rows["claim-one"]["scientific_support"] == "unchecked"
    assert len(rows["claim-one"]["stale_assessment_ids"]) == 1
    assert rows["claim-two"]["scientific_support"] == "supports"
    assert rows["claim-two"]["stale_assessment_ids"] == []


# ---------------------------------------------------------------------------
# W12: only the application records a human judgment
# ---------------------------------------------------------------------------


def test_r2_w12_agent_channels_cannot_record_a_human_judgment(world, tmp_path):
    _two_claim_reference(world, tmp_path)
    before = (world / NOTE_PATH).read_bytes()
    claim = _claim(world, "claim-ev-weights")
    machine = _review(world, NOTE_ID, claim, "supports", "agent-rev", channel="codex")
    assert _error(machine)["code"] == "UNCONFIRMED"
    # The operator path admits every capability, but not a human judgment.
    payload = {"note_id": NOTE_ID, "expected_note_revision": artifact_revision(world, NOTE_ID),
               "claim_id": claim["claim_id"], "expected_claim_sha256": f"sha256:{claim['claim_sha256']}",
               "expected_evidence_digests": claim_rules.evidence_digests(claim),
               "support_verdict": "supports"}
    operator = run_v2_capability(world, approved_v2_envelope(
        world, capability="claim.review.record", payload=payload,
        artifact_ids=[NOTE_ID], idempotency_key="operator-rev"))
    assert "only by Aram's reviewed gesture" in _error(operator)["message"]
    via_operator_ingress = _review(world, NOTE_ID, claim, "supports", "op-rev",
                                   ingress="capability")
    assert via_operator_ingress.returncode == 2
    direct = _los(world, "claim-review-record", "--note", NOTE_ID,
                  "--expected-note-revision", str(artifact_revision(world, NOTE_ID)),
                  "--claim", "claim-ev-weights",
                  "--expected-claim-sha256", f"sha256:{claim['claim_sha256']}",
                  *[arg for digest in claim_rules.evidence_digests(claim)
                    for arg in ("--expected-evidence-digest", digest)],
                  "--verdict", "supports", "--json")
    assert direct.returncode != 0
    assert (world / NOTE_PATH).read_bytes() == before


# ---------------------------------------------------------------------------
# W10/W11: what the reviewer saw must still be true
# ---------------------------------------------------------------------------


def test_r2_w10_w11_review_binds_digests_revision_and_freshness(world, tmp_path):
    _two_claim_reference(world, tmp_path)
    claim = _claim(world, "claim-ev-weights")
    wrong_digest = dict(claim, claim_sha256="0" * 64)
    refused = _review(world, NOTE_ID, wrong_digest, "supports", "bad-digest-2")
    assert refused.returncode != 0
    stale_rev = _review(world, NOTE_ID, claim, "supports", "bad-rev",
                        extra={"expected_note_revision": 0})
    assert stale_rev.returncode != 0
    wrong_evidence = _review(world, NOTE_ID, claim, "supports", "bad-evidence",
                             extra={"expected_evidence_digests": ["1" * 64]})
    assert wrong_evidence.returncode != 0
    incomplete = _review(world, NOTE_ID, claim, "supports", "incomplete",
                         extra={"note_semantic_review": "user-reviewed"})
    assert incomplete.returncode != 0

    # The PDF itself changes after the reviewer has read the pinned evidence.
    assert _check(world, "--note", NOTE_ID)["claims"][0]["status"]["material_freshness"] == "current"
    write_minimal_pdf(world.parent / "materials" / BOOK, ["A replacement edition."])
    unacknowledged = _review(world, NOTE_ID, claim, "supports", "stale-1")
    assert unacknowledged.returncode != 0
    assert "acknowledge_stale_material" in _error(unacknowledged)["message"]
    no_reason = _review(world, NOTE_ID, claim, "supports", "stale-no-reason",
                        extra={"acknowledge_stale_material": True})
    assert "acknowledge_stale_material and a rationale" in _error(no_reason)["message"]
    acknowledged = _review(world, NOTE_ID, claim, "supports", "stale-2",
                           extra={"acknowledge_stale_material": True,
                                  "rationale": "Checked the pinned page by hand."})
    assert acknowledged.returncode == 0, acknowledged.stdout + acknowledged.stderr
    [item] = _claim(world, "claim-ev-weights")["assessments"]
    assert item["acknowledged_stale_material"] is True


# ---------------------------------------------------------------------------
# R2-F02: every general writer protects judgments, origins and review state
# R2-F04: claim-check writes nothing
# ---------------------------------------------------------------------------


def test_r2_w22_general_writers_cannot_tamper_and_check_is_read_only(world, tmp_path):
    obs = _two_claim_reference(world, tmp_path)
    reviewed = _review(world, NOTE_ID, _claim(world, "claim-ev-weights"), "supports", "g-rev")
    assert reviewed.returncode == 0, reviewed.stdout + reviewed.stderr
    raw = (world / NOTE_PATH).read_text(encoding="utf-8")
    meta, body = _note_meta(world)
    frontless = raw[raw.index("---\n", 4) + 4:]

    def attempt(mutate, key: str) -> dict:
        changed = json.loads(json.dumps(meta))
        mutate(changed)
        return _error(_revise(world, tmp_path, NOTE_ID, changed, frontless, key))

    def drop_judgment(m):
        m["claims"][0]["assessments"] = []

    def flip_verdict(m):
        m["claims"][0]["assessments"][0]["support_verdict"] = "contradicts"

    def forge_human(m):
        item = {"claim_sha256": m["claims"][1]["claim_sha256"],
                "evidence_digests": claim_rules.evidence_digests(m["claims"][1]),
                "recorded_at_note_revision": 1, "support_verdict": "supports",
                "method": "human-review", "reviewer_kind": "human", "reviewer_id": "aram",
                "assessed_at": "2026-12-11T12:00:00Z"}
        m["claims"][1]["assessments"] = [{"assessment_id": claim_rules.assessment_id_for(item),
                                          **item}]

    def escalate(m):
        m["semantic_review"] = "user-reviewed"

    def forge_origin(m):
        m["material_analysis"]["research_origins"][0]["observation_record_sha256"] = "e" * 64

    def drop_origin(m):
        del m["claims"][0]["origin"]

    for mutate, needle in ((drop_judgment, "append-only"), (flip_verdict, "append-only"),
                           (forge_human, "human scientific judgment"),
                           (escalate, "user-reviewed"), (forge_origin, "fixed at promotion"),
                           (drop_origin, "fixed at promotion")):
        error = attempt(mutate, f"tamper-{mutate.__name__}")
        assert needle in error["message"], (mutate.__name__, error)
    assert (world / NOTE_PATH).read_text(encoding="utf-8") == raw

    # A fabricated judgment cannot enter through promotion either.
    fabricated = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-fab", "statement": "Fabricated.",
         "evidence": [_quote_evidence()], "assessments": []}], note_id="note-claims-fab")],
        "fab")[0]
    assert fabricated.returncode != 0 and "judgments" in fabricated.stdout + fabricated.stderr

    store = world.parent / "reading-memory"
    before = _tree_bytes(world, store)
    for args in (("--note", NOTE_ID), ("--workspace", "workspace-thesis-mle-medical")):
        _check(world, *args)
    draft = _draft_check(world, tmp_path, {"research_origins": [{"observation_id": obs}],
                                           "claims": [{"claim_id": "claim-x", "origin": {
                                               "observation_id": obs,
                                               "relation": "preserves"}}]}, "pure")
    assert draft["admissible"], draft
    after = _tree_bytes(world, store)
    assert {k: v for k, v in after.items() if "claim-draft-" not in k} == {
        k: v for k, v in before.items() if "claim-draft-" not in k}


# ---------------------------------------------------------------------------
# W02/W03/W09: evidence that is not this source's, not on the page, or moved
# ---------------------------------------------------------------------------


def test_r2_w02_w03_wrong_source_and_excerpt_mismatch_refuse(world, tmp_path):
    before = canonical_fingerprint(world)
    # Identical bytes under a path that is not a member of the cited source.
    wrong_source = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-wrong-source", "statement": "Copied bytes.",
         "evidence": [_quote_evidence(relpath=OTHER_BOOK)]}], note_id="note-claims-w02")],
        "w02")[0]
    assert wrong_source.returncode != 0
    assert "source-membership-mismatch" in wrong_source.stdout + wrong_source.stderr
    mismatch = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-mismatch", "statement": "Not on the page.",
         "evidence": [_quote_evidence("Expected value ignores probabilities.")]}],
        note_id="note-claims-w03")], "w03")[0]
    assert mismatch.returncode != 0
    assert "quote-mismatch" in mismatch.stdout + mismatch.stderr
    assert canonical_fingerprint(world) == before


def test_r2_w09_material_changed_between_prepare_and_save_refuses(world, tmp_path):
    prepared, out = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence()]}])], "w09")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    write_minimal_pdf(world.parent / "materials" / BOOK,
                      ["Expected value weights outcomes by probabilities. Edited."])
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    submitted = run_v2_capability(world, envelope)
    assert submitted.returncode != 0
    assert not (world / NOTE_PATH).exists()


# ---------------------------------------------------------------------------
# W13/W14: one tampered batch item refuses the batch; an exact retry replays
# ---------------------------------------------------------------------------


def test_r2_w13_w14_tampered_batch_item_and_exact_replay(world, tmp_path):
    notes = [
        _draft_note(world, [{"claim_id": "claim-a", "statement": "Expected value weights outcomes.",
                             "evidence": [_quote_evidence()]}], note_id="note-claims-a"),
        _draft_note(world, [{"claim_id": "claim-b", "statement": "A baseline exists.",
                             "evidence": [_quote_evidence("Demo study baseline.")]}],
                    note_id="note-claims-b"),
    ]
    prepared, out = _prepare(world, tmp_path, notes, "batch")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    tampered = json.loads(json.dumps(envelope))
    item = tampered["payload"]["bundle"]["notes"][1]["analysis"]
    item["claims"][0]["assessments"] = [{"assessment_id": "assess-" + "0" * 24}]
    refused = run_v2_capability(world, tampered)
    assert refused.returncode != 0
    for note_id in ("note-claims-a", "note-claims-b"):
        assert not (world / f"knowledge/notes/mathematics/{note_id}.md").exists()

    first = run_v2_capability(world, envelope)
    assert first.returncode == 0, first.stdout + first.stderr
    written = {n: (world / f"knowledge/notes/mathematics/{n}.md").read_bytes()
               for n in ("note-claims-a", "note-claims-b")}
    receipts = sorted((world / "operations/transactions").glob("transaction-*.yaml"))
    again = run_v2_capability(world, envelope)
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["replayed"] is True
    assert json.loads(again.stdout)["transaction_id"] == json.loads(first.stdout)["transaction_id"]
    assert sorted((world / "operations/transactions").glob("transaction-*.yaml")) == receipts
    assert {n: (world / f"knowledge/notes/mathematics/{n}.md").read_bytes()
            for n in written} == written


# ---------------------------------------------------------------------------
# Forged origins and corrupted references
# ---------------------------------------------------------------------------


def test_r2_forged_origins_and_corrupted_references_refuse(world, tmp_path):
    obs = _capture(world)
    forged_digest = _draft_note(world, [
        {"claim_id": "claim-f", "origin": {"observation_id": obs, "relation": "preserves"}}],
        origins=[obs], note_id="note-claims-forged")
    forged_digest["binding"]["research_origins"][0]["observation_record_sha256"] = "a" * 64
    assert _prepare(world, tmp_path, [forged_digest], "forged-1")[0].returncode != 0
    unknown = _draft_note(world, [
        {"claim_id": "claim-u", "origin": {"observation_id": "obs-" + "0" * 24,
                                           "relation": "preserves"}}],
        origins=["obs-" + "0" * 24], note_id="note-claims-unknown")
    assert _prepare(world, tmp_path, [unknown], "forged-2")[0].returncode != 0
    reworded = _draft_note(world, [
        {"claim_id": "claim-r", "statement": "A reworded claim that claims to preserve.",
         "origin": {"observation_id": obs, "relation": "preserves"}}],
        origins=[obs], note_id="note-claims-reworded")
    result = _prepare(world, tmp_path, [reworded], "forged-3")[0]
    assert result.returncode != 0 and "derived-from" in result.stdout + result.stderr

    # The envelope's origin is changed after prepare: save refuses.
    prepared, out = _prepare(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ok", "origin": {"observation_id": obs, "relation": "preserves"}}],
        origins=[obs])], "forged-4")
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    envelope = json.loads((out / "envelope.json").read_text(encoding="utf-8"))
    entry = envelope["payload"]["bundle"]["notes"][0]["analysis"]
    entry["binding"]["research_origins"][0]["observation_record_sha256"] = "b" * 64
    assert run_v2_capability(world, envelope).returncode != 0
    assert not (world / NOTE_PATH).exists()

    # A reference to a claim that does not exist is refused at creation.
    refs = _create_note(world, tmp_path, "note-claims-refs",
                        claim_refs=[{"note_id": NOTE_ID, "claim_id": "claim-none",
                                     "relation": "cites"}])
    assert _error(refs)["message"]


# ---------------------------------------------------------------------------
# W04-W07: interpretation vs quotation, shared anchors, many sources, debate
# ---------------------------------------------------------------------------


def test_r2_w04_to_w07_interpretation_sharing_multisource_and_debate(world, tmp_path):
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}},
        # W04/W05: a different interpretation of the same quoted passage.
        {"claim_id": "claim-ev-overreach",
         "statement": "Expected value is the only sound decision rule.",
         "origin": {"observation_id": obs, "relation": "derived-from"}},
    ], origins=[obs])], "w04")
    check = _check(world, "--note", NOTE_ID)
    rows = {row["claim_id"]: row for row in check["claims"]}
    overreach = rows["claim-ev-overreach"]
    assert overreach["status"]["anchor_verification"] == "text-matched"
    assert overreach["status"]["scientific_support"] == "unchecked"
    assert {r["match"] for r in overreach["related_claims"]} == {"same-anchor"}
    judged = _review(world, NOTE_ID, _claim(world, "claim-ev-overreach"), "contradicts", "w04")
    assert judged.returncode == 0, judged.stdout + judged.stderr
    row = next(r for r in _check(world, "--note", NOTE_ID)["claims"]
               if r["claim_id"] == "claim-ev-overreach")
    assert row["status"]["anchor_verification"] == "text-matched"
    assert (row["status"]["scientific_support"], row["status"]["assessor_kind"]) == (
        "contradicts", "human")

    # W06: one claim, two independently registered sources. W07: preserve
    # the disagreement with the first source as an explicit claim reference.
    import materials_manifest

    from learning_os.domain.material_inventory import render_manifest

    independent_source = "source-independent-study"
    independent_pdf = f"{independent_source}/ablation.pdf"
    independent_quote = "In validation we estimated expected value with uniform weights."
    materials = world.parent / "materials"
    write_minimal_pdf(materials / independent_pdf, [independent_quote])
    (materials / ".flat" / independent_source).symlink_to(Path("..") / independent_source)
    sources_path = world / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"].append({
        "id": independent_source, "title": "Independent validation study", "type": "paper",
        "material": f"material://{independent_pdf}",
    })
    sources_path.write_text(yaml.safe_dump(sources, sort_keys=False), encoding="utf-8")
    manifest = materials_manifest.build(materials)
    manifest["captured"] = "2026-12-11"
    (world / "records/materials-manifest.yaml").write_text(render_manifest(manifest), encoding="utf-8")
    multi = _create_note(world, tmp_path, "note-claims-synthesis", [
        {"claim_id": "claim-across", "statement": "Both pages discuss validation.",
         "evidence": [_quote_evidence("Second page with validation score 0.8677", page=2),
                      _quote_evidence(independent_quote, relpath=independent_pdf,
                                      source_id=independent_source)]},
        {"claim_id": "claim-uniform-weights", "statement": independent_quote,
         "evidence": [_quote_evidence(independent_quote, relpath=independent_pdf,
                                      source_id=independent_source)]},
    ], claim_refs=[{"note_id": NOTE_ID, "claim_id": "claim-ev-weights",
                     "relation": "contradicts"}])
    assert multi.returncode == 0, multi.stdout + multi.stderr
    synthesis = _check(world, "--note", "note-claims-synthesis")
    claims = {row["claim_id"]: row for row in synthesis["claims"]}
    claim_row = claims["claim-across"]
    assert {a["source_id"] for a in claims["claim-uniform-weights"]["anchors"]} == {independent_source}
    assert {(a["source_id"], a["material_relpath"]) for a in claim_row["anchors"]} == {
        (SRC, BOOK), (independent_source, independent_pdf),
    }
    assert claim_row["status"]["source_identity"] == "registered-member"
    assert synthesis["claim_refs"] == [{"note_id": NOTE_ID, "claim_id": "claim-ev-weights",
                                        "relation": "contradicts", "status": "current"}]
    cited = next(r for r in _check(world, "--note", NOTE_ID)["claims"]
                 if r["claim_id"] == "claim-ev-weights")
    assert {"note_id": "note-claims-synthesis", "claim_id": None, "match": "claim-ref",
            "relation": "contradicts", "lifecycle": "current", "applicability": "current",
            "target_claim_sha256": cited["claim_sha256"]} in cited["related_claims"]
    # Neither note was rewritten by the other.
    assert _claim(world, "claim-ev-weights")["assessments"] == []


# ---------------------------------------------------------------------------
# W15/W16/W18: canonical without private memory, supersession, discovery
# ---------------------------------------------------------------------------


def test_r2_w15_w16_w18_canonical_alone_supersession_and_discovery(world, tmp_path):
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}], origins=[obs])], "w15")
    old = _claim(world, "claim-ev-weights")
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights-v2",
         "statement": "Expected value weights each outcome value by its probability.",
         "evidence": [_quote_evidence()],
         "supersedes_claim": {"note_id": NOTE_ID, "claim_id": "claim-ev-weights",
                              "reason": "Clearer wording."}}],
        note_id="note-claims-v2")], "w16")
    newer = _claim(world, "claim-ev-weights-v2", "note-claims-v2")
    assert newer["supersedes_claim"]["claim_sha256"] == old["claim_sha256"]
    assert _claim(world, "claim-ev-weights") == old

    shutil.rmtree(world.parent / "reading-memory")
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    issues = [i for i in validate(load_repo(world)) if i.severity == "E"]
    assert issues == []
    assert _check(world, "--note", NOTE_ID)["claims"][0]["status"]["anchor_verification"] == (
        "text-matched")

    found = _ok(_los(world, "search", "outcome value by its probability", "--content",
                     "--json"))
    [discovered] = found["items"]
    assert discovered["id"] == "note-claims-v2"
    [rediscovered_claim] = _check(world, "--note", discovered["id"])["claims"]
    assert rediscovered_claim["claim_sha256"] == newer["claim_sha256"]


def test_r2_w17_backup_restore_round_trip_keeps_claims_with_or_without_reading_memory(
        world, tmp_path):
    """Claims live in Core note bytes: a restore carries them, and a Core restored
    without the private reading store still validates and checks them (AD-12)."""
    from test_research_memory import _build_minimal_ui

    from learning_os.app.backup_manifest import build_backup_manifest, verify_backup_manifest
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}], origins=[obs])], "w17")
    claim = _claim(world, "claim-ev-weights")
    _review(world, NOTE_ID, claim, "supports", "w17-review")
    reviewed, _ = _note_meta(world)
    ui = _build_minimal_ui(world.parent)
    manifest = build_backup_manifest(world, ui_root=ui)
    note_rel = next(row["path"] for row in manifest["entries"]
                    if row["root"] == "core" and row["path"].endswith(f"{NOTE_ID}.md"))
    assert (world / note_rel).is_file()

    full = tmp_path / "full" / "LearningOS"
    shutil.copytree(world, full / "repository", symlinks=True)
    shutil.copytree(world.parent / "materials", full / "materials", symlinks=True)
    shutil.copytree(world.parent / "reading-memory", full / "reading-memory", symlinks=True,
                    ignore=shutil.ignore_patterns(".lock", ".journal"))
    shutil.copytree(ui, full / "obsidian-ui", symlinks=True)
    verified = verify_backup_manifest(
        world, manifest, restored_core=full / "repository",
        restored_ui=full / "obsidian-ui", restored_materials=full / "materials")
    assert verified["ok"], verified["issues"]

    core_only = tmp_path / "core-only" / "LearningOS"
    shutil.copytree(world, core_only / "repository", symlinks=True)
    shutil.copytree(world.parent / "materials", core_only / "materials", symlinks=True)
    restored = core_only / "repository"
    assert not (core_only / "reading-memory").exists()
    assert [i for i in validate(load_repo(restored)) if i.severity == "E"] == []
    assert _note_meta(restored)[0]["claims"] == reviewed["claims"]
    [row] = _check(restored, "--note", NOTE_ID)["claims"]
    assert row["status"]["scientific_support"] == "supports"
    assert row["status"]["assessor_kind"] == "human"


def test_r2_validator_catches_hand_edited_claims(world, tmp_path):
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}], origins=[obs])], "val")
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    path = world / NOTE_PATH
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("verdict", "verdict").replace(
        "statement: Expected value weights outcome values by probabilities.",
        "statement: Expected value weights outcome values."), encoding="utf-8")
    codes = {i.code for i in validate(load_repo(world)) if i.severity == "E"}
    assert "CLAIM-INVALID" in codes


# ---------------------------------------------------------------------------
# C01: physical evidence binding integrity
# ---------------------------------------------------------------------------


EDITABLE_ID = "note-claims-c01"
EDITABLE_PATH = f"knowledge/notes/mathematics/{EDITABLE_ID}.md"


def _editable_claim(world, tmp_path) -> None:
    created = _create_note(world, tmp_path, EDITABLE_ID, [
        {"claim_id": "claim-ev-weights", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence()]}])
    assert created.returncode == 0, created.stdout + created.stderr


def _reference_claim(world, tmp_path, tag: str = "c01") -> str:
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}], origins=[obs])], tag)
    return obs


def _anchor_view(world: Path, note_id: str = EDITABLE_ID) -> tuple[dict, str]:
    return _note_meta(world, note_id)


def test_r2_c01_changed_material_path_is_reverified(world, tmp_path):
    """A changed physical binding must not inherit the old anchor's exemption."""
    _editable_claim(world, tmp_path)
    before = (world / EDITABLE_PATH).read_bytes()

    # The same bytes under a path that is not a member of the cited source.
    meta, body = _anchor_view(world)
    meta["claims"][0]["evidence_anchors"][0]["material_relpath"] = OTHER_BOOK
    wrong_source = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-wrong-source")
    assert "source-membership-mismatch" in _error(wrong_source)["message"]
    assert (world / EDITABLE_PATH).read_bytes() == before

    # The same source, a file whose bytes are not the pinned digest.
    meta, body = _anchor_view(world)
    meta["claims"][0]["evidence_anchors"][0]["material_relpath"] = MLE_PDF
    wrong_bytes = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-wrong-bytes")
    assert "digest" in _error(wrong_bytes)["message"].lower()
    assert (world / EDITABLE_PATH).read_bytes() == before

    # Server-owned admission metadata is not a writer's to change.
    meta, body = _anchor_view(world)
    meta["claims"][0]["evidence_anchors"][0]["admission_verification"]["checked_at"] = (
        "2020-01-01T00:00:00Z")
    metadata = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-metadata")
    assert "admission metadata" in _error(metadata)["message"]
    assert (world / EDITABLE_PATH).read_bytes() == before

    # Nor is it excused by moving the physical binding in the same revision.
    meta, body = _anchor_view(world)
    anchor = meta["claims"][0]["evidence_anchors"][0]
    anchor["material_relpath"] = f"{SRC}/book-alias.pdf"
    anchor["admission_verification"]["checked_at"] = "2020-01-01T00:00:00Z"
    combined = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-metadata-move")
    assert "admission metadata" in _error(combined)["message"]
    assert (world / EDITABLE_PATH).read_bytes() == before


def test_r2_c01_unchanged_binding_is_exempt_and_aliases_reverify(world, tmp_path):
    """An actually unchanged binding keeps its exemption; a byte-identical alias re-verifies."""
    _editable_claim(world, tmp_path)
    materials = world.parent / "materials"
    moved = world.parent / "materials-moved"
    meta, body = _anchor_view(world)
    meta["title"] = "Note renamed while materials are away"
    materials.rename(moved)
    try:
        renamed = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-exempt")
        assert renamed.returncode == 0, (
            "an unchanged historical anchor must not need live material: "
            + renamed.stdout + renamed.stderr)
    finally:
        moved.rename(materials)

    # A byte-identical path in the same source is a legitimate alias: it is
    # re-verified rather than exempted, and then accepted.
    alias_rel = f"{SRC}/book-alias.pdf"
    alias = materials / alias_rel
    alias.write_bytes((materials / BOOK).read_bytes())
    import materials_manifest

    from learning_os.domain.material_inventory import render_manifest

    manifest = materials_manifest.build(materials)
    manifest["captured"] = "2026-12-11"
    (world / "records/materials-manifest.yaml").write_text(
        render_manifest(manifest), encoding="utf-8")
    meta, body = _anchor_view(world)
    original_digest = meta["claims"][0]["evidence_anchors"][0]["anchor_sha256"]
    meta["claims"][0]["evidence_anchors"][0]["material_relpath"] = alias_rel
    aliased = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-alias")
    assert aliased.returncode == 0, aliased.stdout + aliased.stderr
    meta, _ = _anchor_view(world)
    anchor = meta["claims"][0]["evidence_anchors"][0]
    assert anchor["material_relpath"] == alias_rel
    assert anchor["anchor_sha256"] == original_digest
    assert _check(world, "--note", EDITABLE_ID)["claims"][0]["status"][
        "anchor_verification"] == "text-matched"


FORGED_ADMISSION = {"extractor": "forged-extractor", "checked_at": "2020-01-01T00:00:00Z"}


def _forged(anchor: dict) -> dict:
    forged = copy.deepcopy(anchor)
    forged["admission_verification"].update(FORGED_ADMISSION)
    return forged


def test_r2_c01_new_anchors_carry_the_servers_admission_record(world, tmp_path):
    """D-F1: a claim or anchor note.revise adds stores the server's record, not the caller's."""
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    _editable_claim(world, tmp_path)
    draft = _draft_check(world, tmp_path, {"role": "synthesis", "claims": [
        {"claim_id": "claim-ev-weights", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence(), _quote_evidence("Demo study baseline.")]},
        {"claim_id": "claim-baseline", "statement": "The demo study names a baseline.",
         "evidence": [_quote_evidence("Demo study baseline.")]}]}, "c01-new-anchors")
    assert draft["admissible"], draft
    grown, added = draft["canonical_claims"]
    server = {(anchor["anchor_sha256"]): dict(anchor["admission_verification"])
              for claim in (grown, added) for anchor in claim["evidence_anchors"]}

    meta, body = _anchor_view(world)
    stored_first = meta["claims"][0]["evidence_anchors"][0]
    # The existing claim keeps its historical anchor and gains a second one;
    # a new claim arrives. Every new anchor carries a forged record.
    grown["evidence_anchors"] = [stored_first, _forged(grown["evidence_anchors"][1])]
    added["evidence_anchors"] = [_forged(added["evidence_anchors"][0])]
    meta["claims"] = [grown, added]
    body = body.split("<!-- los-claim:begin")[0] + "\n\n".join(
        claim_rules.render_claim_block(claim) for claim in (grown, added)) + "\n"
    revised = _revise(world, tmp_path, EDITABLE_ID, meta, body, "c01-new-anchors")
    assert revised.returncode == 0, revised.stdout + revised.stderr

    stored, stored_body = _anchor_view(world)
    assert stored_body == body
    first, second = stored["claims"][0]["evidence_anchors"]
    assert first == stored_first, "a historical record stays as it was admitted"
    for anchor in (second, stored["claims"][1]["evidence_anchors"][0]):
        record = anchor["admission_verification"]
        assert record["extractor"] == server[anchor["anchor_sha256"]]["extractor"]
        assert record["status"] == server[anchor["anchor_sha256"]]["status"]
        assert record["checked_at"] != FORGED_ADMISSION["checked_at"], (
            "the server stamps its own verification time")
    assert not {i.code for i in validate(load_repo(world)) if i.severity == "E"}


# ---------------------------------------------------------------------------
# C02: referenced observations are not promotion
# ---------------------------------------------------------------------------


def _analysis_with_origins_only(world: Path, *, note_id: str, origins: list[str]) -> dict:
    binding = _binding(world, BOOK, origins=origins)
    return {
        "id": note_id, "title": f"Analysis {note_id}",
        "path": f"knowledge/notes/mathematics/{note_id}.md",
        "binding": binding,
        "body": f"# {note_id}\n\nWhat the passage says, in my words.\n",
    }


def test_r2_c02_referenced_origins_are_not_promotion(world, tmp_path):
    """A binding may cite an observation without promoting a claim; say so."""
    obs = _capture(world)
    _promote(world, tmp_path, [_analysis_with_origins_only(
        world, note_id="note-claims-origin-only", origins=[obs])], "c02-ref")
    inspect = _ok(_los(world, "research-inspect", obs, "--json"))
    assert inspect["canonical_status"] == "referenced"
    assert inspect["promoted_note_ids"] == []
    assert inspect["canonical_links"] == [
        {"note_id": "note-claims-origin-only", "relation": "binding-origin"}]

    # The same observation promoted by an actual claim is promotion.
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}],
        note_id="note-claims-promoted", origins=[obs])], "c02-promoted")
    inspect = _ok(_los(world, "research-inspect", obs, "--json"))
    assert inspect["canonical_status"] == "promoted"
    assert inspect["promoted_note_ids"] == ["note-claims-promoted"]
    assert {"note_id": "note-claims-origin-only", "relation": "binding-origin"} in (
        inspect["canonical_links"])


def test_r2_c02_derived_from_is_not_preservation_and_canonical_stands_alone(world, tmp_path):
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-overreach",
         "statement": "Expected value is the only sound decision rule.",
         "origin": {"observation_id": obs, "relation": "derived-from"}}],
        origins=[obs])], "c02-derived")
    inspect = _ok(_los(world, "research-inspect", obs, "--json"))
    assert inspect["canonical_status"] == "derived"
    assert inspect["promoted_note_ids"] == []
    assert inspect["canonical_links"] == [
        {"note_id": NOTE_ID, "relation": "derived-from"},
        {"note_id": NOTE_ID, "relation": "binding-origin"}]

    shutil.rmtree(world.parent / "reading-memory")
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    assert [i for i in validate(load_repo(world)) if i.severity == "E"] == []
    assert _check(world, "--note", NOTE_ID)["claims"][0]["status"][
        "anchor_verification"] == "text-matched"


def test_r2_c02_mixed_relations_take_the_strongest_status(world, tmp_path):
    """One observation cited, derived from and preserved reports all of it."""
    obs = _capture(world)
    _promote(world, tmp_path, [_analysis_with_origins_only(
        world, note_id="note-claims-mix-reference", origins=[obs])], "c02-mix-ref")
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-mix-derived",
         "statement": "Expected value is the only sound decision rule.",
         "origin": {"observation_id": obs, "relation": "derived-from"}}],
        note_id="note-claims-mix-derived", origins=[obs])], "c02-mix-derived")
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-mix-preserves",
         "origin": {"observation_id": obs, "relation": "preserves"}}],
        note_id="note-claims-mix-promoted", origins=[obs])], "c02-mix-promoted")

    inspect = _ok(_los(world, "research-inspect", obs, "--json"))
    assert inspect["canonical_status"] == "promoted"
    assert inspect["promoted_note_ids"] == ["note-claims-mix-promoted"]
    links = [(row["note_id"], row["relation"]) for row in inspect["canonical_links"]]
    assert len(links) == len(set(links))
    assert set(links) == {
        ("note-claims-mix-promoted", "preserves"),
        ("note-claims-mix-derived", "derived-from"),
        ("note-claims-mix-reference", "binding-origin"),
        ("note-claims-mix-derived", "binding-origin"),
        ("note-claims-mix-promoted", "binding-origin"),
    }


# ---------------------------------------------------------------------------
# C03: complete claim-block validation
# ---------------------------------------------------------------------------


def _claim_block(claim_id: str, statement: str) -> str:
    return (f"<!-- los-claim:begin id={claim_id} -->\n"
            f"> **Statement:** {statement}\n"
            f"<!-- los-claim:end id={claim_id} -->")


def test_r2_c03_duplicate_statement_and_extra_blocks_refuse(world, tmp_path):
    claims = [{"claim_id": "claim-one", "statement": "Expected value weights outcomes.",
               "evidence": [_quote_evidence()]}]
    created = _create_note(world, tmp_path, "note-claims-blocks", claims)
    assert created.returncode == 0, created.stdout + created.stderr
    meta, body = _note_meta(world, "note-claims-blocks")

    # A second statement line inside the declared block.
    doubled = body.replace(
        "> **Statement:** Expected value weights outcomes.",
        "> **Statement:** Expected value weights outcomes.\n"
        "> **Statement:** Expected value weights each outcome.")
    doubled_revise = _revise(world, tmp_path, "note-claims-blocks", meta, doubled, "c03-double")
    assert "statement lines; exactly one is required" in _error(doubled_revise)["message"]

    # An extra block the frontmatter never declared.
    extra = body.rstrip("\n") + "\n\n" + _claim_block("claim-extra", "An extra claim.")
    extra_revise = _revise(world, tmp_path, "note-claims-blocks", meta, extra, "c03-extra")
    assert "does not declare" in _error(extra_revise)["message"]

    # A block for a declared claim, repeated.
    repeated = body.rstrip("\n") + "\n\n" + _claim_block(
        "claim-one", "Expected value weights outcomes.")
    repeated_revise = _revise(world, tmp_path, "note-claims-blocks", meta, repeated, "c03-repeat")
    assert "repeats" in _error(repeated_revise)["message"]


def test_r2_c03_reference_bodies_get_the_same_block_rules(world, tmp_path):
    _reference_claim(world, tmp_path, "c03-ref")
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    path = world / NOTE_PATH
    original = path.read_text(encoding="utf-8")
    try:
        # A second statement inside the rendered claim block.
        path.write_text(original.replace(
            "> **Statement:** Expected value weights outcome values by probabilities.",
            "> **Statement:** Expected value weights outcome values by probabilities.\n"
            "> **Statement:** A contradictory second statement."),
            encoding="utf-8")
        codes = {i.code for i in validate(load_repo(world)) if i.severity == "E"}
        assert "CLAIM-INVALID" in codes

        # An extra undeclared block after the rendered section.
        path.write_text(original.rstrip("\n") + "\n\n"
                        + _claim_block("claim-extra", "An extra claim.") + "\n",
                        encoding="utf-8")
        codes = {i.code for i in validate(load_repo(world)) if i.severity == "E"}
        assert "CLAIM-INVALID" in codes
    finally:
        path.write_text(original, encoding="utf-8")


# ---------------------------------------------------------------------------
# C04: draft preflight uses the admission predicates
# ---------------------------------------------------------------------------


def test_r2_c04_draft_rejects_what_admission_rejects(world, tmp_path):
    obs = _capture(world)
    reworded = _draft_check(world, tmp_path, {
        "research_origins": [{"observation_id": obs}],
        "claims": [{"claim_id": "claim-r", "statement": "A reworded claim that claims to preserve.",
                    "origin": {"observation_id": obs, "relation": "preserves"}}]}, "c04-preserves")
    assert reworded["admissible"] is False
    assert any("preserves" in problem for problem in reworded["problems"])

    unshared = _draft_check(world, tmp_path, {
        "research_origins": [{"observation_id": obs}],
        "claims": [{"claim_id": "claim-d", "statement": "An unrelated interpretation.",
                    "origin": {"observation_id": obs, "relation": "derived-from"},
                    "evidence": [_quote_evidence(
                        "Second page with validation score 0.8677", page=2)]}]}, "c04-derived")
    assert unshared["admissible"] is False
    assert any("derived-from" in problem for problem in unshared["problems"])

    duplicate = _draft_check(world, tmp_path, {
        "claims": [
            {"claim_id": "claim-same", "statement": "Expected value weights outcomes.",
             "evidence": [_quote_evidence()]},
            {"claim_id": "claim-same", "statement": "A second statement.",
             "evidence": [_quote_evidence("Demo study baseline.")]}]}, "c04-duplicate")
    assert duplicate["admissible"] is False
    assert any("twice" in problem for problem in duplicate["problems"])

    too_long = _draft_check(world, tmp_path, {
        "claims": [{"claim_id": "claim-long", "statement": "x" * 2001,
                    "evidence": [_quote_evidence()]}]}, "c04-schema")
    assert too_long["admissible"] is False
    assert too_long["problems"]


def test_r2_c04_editable_draft_with_an_origin_fails_like_note_create(world, tmp_path):
    """D-F2: the draft check and the writers share one role/origin rule and reason."""
    obs = _capture(world)
    claims = [{"claim_id": "claim-o", "statement": "Expected value weights outcomes.",
               "origin": {"observation_id": obs, "relation": "derived-from"},
               "evidence": [_quote_evidence()]}]
    draft = _draft_check(world, tmp_path, {
        "role": "synthesis", "research_origins": [{"observation_id": obs}],
        "claims": claims}, "c04-editable-origin")
    assert draft["admissible"] is False, draft

    note_id = "note-c04-editable-origin"
    body_file = tmp_path / "body-c04.md"
    body_file.write_text(f"# {note_id}\n", encoding="utf-8")
    created = approved_v2_cli(
        world, "note-create", "--note", json.dumps({
            "id": note_id, "title": "Editable note with an origin", "role": "synthesis",
            "path": f"knowledge/notes/mathematics/{note_id}.md", "claims": claims}),
        "--body-file", str(body_file), "--body-file-sha256", file_sha256(body_file),
        artifact_ids=[note_id], idempotency_key="c04-editable-origin")
    refusal = _error(created)["message"]
    assert "note.analysis.*" in refusal
    assert any(problem in refusal for problem in draft["problems"]), (draft["problems"], refusal)

    # The reference role, the analysis writers' role, still checks clean.
    reference = _draft_check(world, tmp_path, {
        "research_origins": [{"observation_id": obs}],
        "claims": [{"claim_id": "claim-o", "origin": {"observation_id": obs,
                                                      "relation": "preserves"}}]},
        "c04-reference-origin")
    assert reference["admissible"] is True, reference


# ---------------------------------------------------------------------------
# C05: workspace rediscovery after canonical promotion
# ---------------------------------------------------------------------------


def test_r2_c05_promotion_carries_the_origin_workspace(world, tmp_path):
    obs = _capture(world)
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-ev-weights",
         "origin": {"observation_id": obs, "relation": "preserves"}}], origins=[obs])], "c05")
    meta, _ = _note_meta(world)
    assert meta["contexts"] == [WS_DELEGATED]

    # A fresh process finds the note by workspace, without its note id.
    found = _check(world, "--workspace", WS_DELEGATED)
    assert [row["note_id"] for row in found["claims"]] == [NOTE_ID]
    elsewhere = _check(world, "--workspace", WS_OTHER)
    assert elsewhere["claims"] == []


def test_r2_c05_multi_origin_promotion_joins_no_workspace_by_itself(world, tmp_path):
    """Origins from two workspaces must not silently join the note to both."""
    first = _capture(world)
    second = _capture_in(world, WS_OTHER, "A second workspace's passage.")
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-mix-first",
         "origin": {"observation_id": first, "relation": "preserves"}},
        {"claim_id": "claim-mix-second",
         "origin": {"observation_id": second, "relation": "preserves"}}],
        origins=[first, second])], "c05-mixed")
    meta, body = _note_meta(world)
    assert "contexts" not in meta
    assert _check(world, "--workspace", WS_DELEGATED)["claims"] == []
    assert _check(world, "--workspace", WS_OTHER)["claims"] == []

    # Joining a workspace is deliberate; a governed revise is how a writer does it.
    meta["contexts"] = [WS_OTHER]
    revised = _revise(world, tmp_path, NOTE_ID, meta, body, "c05-retag")
    assert revised.returncode == 0, revised.stdout + revised.stderr
    found = _check(world, "--workspace", WS_OTHER)
    assert {row["note_id"] for row in found["claims"]} == {NOTE_ID}
    # Retagging changes discovery only; both origin declarations survive intact.
    meta, _ = _note_meta(world)
    assert [origin["observation_id"] for origin in
            meta["material_analysis"]["research_origins"]] == [first, second]


# ---------------------------------------------------------------------------
# C06: historical provenance fields
# ---------------------------------------------------------------------------


def test_r2_c06_new_references_must_name_the_real_revision(world, tmp_path):
    _reference_claim(world, tmp_path, "c06")
    cited_revision = artifact_revision(world, NOTE_ID)
    citing = _create_note(world, tmp_path, "note-claims-citing", claim_refs=[
        {"note_id": NOTE_ID, "claim_id": "claim-ev-weights", "relation": "cites"}])
    assert citing.returncode == 0, citing.stdout + citing.stderr
    meta, body = _note_meta(world, "note-claims-citing")
    assert meta["claim_refs"][0]["source_note_revision"] == cited_revision

    forged = json.loads(json.dumps(meta))
    forged["claim_refs"].append({
        "note_id": NOTE_ID, "source_note_revision": cited_revision + 7,
        "claim_id": "claim-ev-weights",
        "claim_sha256": meta["claim_refs"][0]["claim_sha256"], "relation": "supports"})
    refused = _revise(world, tmp_path, "note-claims-citing", forged, body, "c06-revision")
    assert "revision" in _error(refused)["message"]

    honest = json.loads(json.dumps(meta))
    honest["claim_refs"].append({
        "note_id": NOTE_ID, "source_note_revision": cited_revision,
        "claim_id": "claim-ev-weights",
        "claim_sha256": meta["claim_refs"][0]["claim_sha256"], "relation": "supports"})
    accepted = _revise(world, tmp_path, "note-claims-citing", honest, body, "c06-honest")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr


def test_r2_c06_old_references_stay_historical_and_supersession_is_fixed(world, tmp_path):
    cited_id = "note-claims-cited"
    created = _create_note(world, tmp_path, cited_id, [
        {"claim_id": "claim-cited", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence()]}])
    assert created.returncode == 0, created.stdout + created.stderr
    citing = _create_note(world, tmp_path, "note-claims-history", claim_refs=[
        {"note_id": cited_id, "claim_id": "claim-cited", "relation": "cites"}])
    assert citing.returncode == 0, citing.stdout + citing.stderr
    old = _claim(world, "claim-cited", cited_id)
    meta, body = _note_meta(world, cited_id)
    meta["claims"][0]["statement"] = "Expected value weights each outcome value."
    meta["claims"][0]["claim_sha256"] = claim_rules.claim_digest(meta["claims"][0])
    changed = _revise(world, tmp_path, cited_id, meta, body.replace(
        "Expected value weights outcomes.",
        "Expected value weights each outcome value."), "c06-edit")
    assert changed.returncode == 0, changed.stdout + changed.stderr

    # The old reference is a historical record: revising the citing note's
    # title does not re-validate it against the changed claim.
    citing_meta, citing_body = _note_meta(world, "note-claims-history")
    citing_meta["title"] = "A renamed synthesis"
    kept = _revise(world, tmp_path, "note-claims-history", citing_meta, citing_body, "c06-keep")
    assert kept.returncode == 0, kept.stdout + kept.stderr
    from learning_os.derive.validation import validate
    from learning_os.store.loader import load_repo

    warnings = {i.code for i in validate(load_repo(world)) if i.severity == "W"}
    assert "CLAIM-REF-CHANGED" in warnings

    # Supersession metadata is fixed once written and pinned to the real
    # superseded digest at creation.
    newer = _create_note(world, tmp_path, "note-claims-newer", [
        {"claim_id": "claim-successor", "statement": "Expected value weights outcomes.",
         "evidence": [_quote_evidence()],
         "supersedes_claim": {"note_id": cited_id, "claim_id": "claim-cited",
                              "reason": "Clearer wording."}}])
    assert newer.returncode == 0, newer.stdout + newer.stderr
    current = _claim(world, "claim-cited", cited_id)
    successor_meta, successor_body = _note_meta(world, "note-claims-newer")
    assert successor_meta["claims"][0]["supersedes_claim"]["claim_sha256"] == (
        current["claim_sha256"])
    assert current["claim_sha256"] != old["claim_sha256"]
    successor_meta["claims"][0]["supersedes_claim"]["claim_sha256"] = "0" * 64
    tampered = _revise(world, tmp_path, "note-claims-newer", successor_meta,
                       successor_body, "c06-supersedes")
    assert "supersess" in _error(tampered)["message"].lower()


def test_later_study_recovers_corrected_evidence_and_unresolved_question(world, tmp_path):
    """Independent ledgers and human judgments survive a fresh CLI process."""
    from gateway_helpers import approved_v2_call

    from learning_os.derive.abilities import read_ability_observations
    from learning_os.store.loader import load_repo

    aid = "ability-demo-expectation"
    ability = {
        "id": aid, "title": "Explain a finite expectation",
        "claim": "Weight each outcome by its probability.",
        "conditions": ["finite support"], "evidence_spec": ["correct weighting"],
        "concept_ids": ["concept-expected-value"], "module_ids": ["module-demo"],
        "preparation_routes": [],
        "review": {"state": "reviewed", "reviewed_by": "test reviewer", "reviewed_on": "2026-09-23"},
    }
    (world / "knowledge/abilities.yaml").write_text(
        yaml.safe_dump({"abilities": [ability], "bridges": []}), encoding="utf-8")
    question = "What changes for infinite support?"
    draft = _draft_note(world, [{"claim_id": "claim-weighted",
                                "statement": "Expected value weights outcomes by probabilities.",
                                "evidence": [_quote_evidence()]}])
    draft["body"] = f"# Expected value\n\n## Open question\n\n{question}\n"
    _promote(world, tmp_path, [draft], "continuity")
    first = None
    for i, (result, claim) in enumerate((
        ("incorrect", "I used equal weights for unequal probabilities."),
        ("correct", "I multiplied each outcome by its own probability."),
    )):
        payload = {
            "workspace": "workspace-demo", "ability": aid, "claim": claim,
            "work_ref": f"conversation://test/work-{i}", "confirmation_ref": f"conversation://test/confirmed-{i}",
            "activity": "finite distribution exercise", "result": result,
            "assistance": "none", "condition": ability["conditions"],
            "evidence_tag": ability["evidence_spec"] if i else [],
            **({"supersedes": first} if first else {}),
        }
        write = approved_v2_call(world, capability="learner.ability-observation.append",
                                 payload=payload, artifact_ids=["workspace-demo"],
                                 idempotency_key=f"continuity-{i}")
        assert write.returncode == 0, write.stderr + write.stdout
        if not i:
            first = read_ability_observations(load_repo(world))[0]["id"]
            review = _review(world, NOTE_ID, _claim(world, "claim-weighted"), "supports", "review-continuity")
            assert review.returncode == 0, review.stderr
    history = _ok(_los(world, "ability-context", aid, "--section", "evidence", "--json"))
    rows = history["observations"]
    assert {row["result"] for row in rows} == {"correct", "incorrect"}
    assert next(row for row in rows if row["result"] == "correct")["supersedes"] == first
    summary = _ok(_los(world, "ability-context", aid, "--brief", "--json"))["evidence_summary"]
    assert (summary["total"], summary["active"], summary["superseded"]) == (2, 1, 1)
    result = _ok(_los(world, "research-context", "expected value", "--include", "claims"))
    [current] = result["canonical_notes_and_claims"]["items"]
    assert current["claim_id"] == "claim-weighted" and current["status"]["scientific_support"] == "supports"
    later = _ok(_los(world, "note-read", NOTE_ID, "--query", "open question", "--json"))
    assert question in json.dumps(later)
