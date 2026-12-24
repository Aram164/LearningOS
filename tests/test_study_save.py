"""Step 3 study saving: permission, receipt and manifest-``earlier`` contract."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml
from repo_builders import write_minimal_pdf

from learning_os.adapters import study_ingress
from learning_os.domain.material_inventory import (
    earlier_problems,
    manifest_entry_problems,
    render_manifest,
)
from learning_os.store.contracts.json_schema import transaction_receipt_errors


def _receipt(**metadata: object) -> dict:
    return {
        "schema_version": 2,
        "id": "transaction-20261224-100000-001",
        "type": "transaction-receipt",
        "status": "committed",
        "capability": "study.save",
        "committed_at": "2026-12-24T10:00:00+01:00",
        "snapshot_before": "sha256:" + "1" * 64,
        "snapshot_after": "sha256:" + "2" * 64,
        "expected_revisions": {},
        "artifact_revisions": {"note-demo": {"before": 0, "after": 1}},
        "writes": [],
        "metadata": {
            "data_roots_sha256": "sha256:" + "3" * 64,
            "fingerprint_definition": 2,
            **metadata,
        },
        "authority": {
            "capability_contract_version": 2,
            "enforced": True,
            "grants": [],
        },
        "request": {
            "channel": "codex",
            "request_id": "request-study-1",
            "idempotency_key": "idem-study-1",
            "intent_sha256": "sha256:" + "6" * 64,
            "approval": {
                "kind": "operator-approval",
                "subject_sha256": "sha256:" + "7" * 64,
            },
        },
    }


def test_all_historical_receipts_still_validate(repo_root: Path) -> None:
    receipts = sorted((repo_root / "operations" / "transactions").glob("transaction-*.yaml"))
    # 530 receipts from the Step 0/1/2 Code A baseline plus the 170 migrated
    # Step 2 data receipts present in the integrated worktree.
    assert len(receipts) == 700
    for path in receipts:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        present, errors = transaction_receipt_errors(repo_root, data)
        assert present
        assert errors == [], (path.name, [str(error) for error in errors])


def test_study_chat_receipt_requires_delegation_digest(repo_root: Path) -> None:
    run = {
        "id": "run-20261224-1a2b3c4d",
        "items": [{"id": "note-demo", "sha256": "5" * 64}],
    }
    base = dict(
        ingress="study-chat",
        run=run,
        created_ids=["note-demo"],
        updated_ids=[],
    )
    present, errors = transaction_receipt_errors(
        repo_root, _receipt(**base, delegation_sha256="sha256:" + "4" * 64)
    )
    assert present and errors == []

    without_digest = _receipt(**base)
    present, errors = transaction_receipt_errors(repo_root, without_digest)
    assert present and errors

    unknown_capability = _receipt(
        **base, delegation_sha256="sha256:" + "4" * 64
    )
    unknown_capability["capability"] = "note.create"
    present, errors = transaction_receipt_errors(repo_root, unknown_capability)
    assert present and errors

    wrong_channel = _receipt(**base, delegation_sha256="sha256:" + "4" * 64)
    wrong_channel["request"]["channel"] = "operator"
    present, errors = transaction_receipt_errors(repo_root, wrong_channel)
    assert present and errors


def test_study_agent_delegation_has_the_declared_shape(repo_root: Path) -> None:
    path = repo_root / "system/contracts/delegations/study-agent.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(data) == {
        "schema_version", "delegate", "granted_by", "granted", "expires",
        "status", "capability", "channel", "max_operations",
    }
    assert data["schema_version"] == 1
    assert data["delegate"] == "study-agent"
    assert data["granted_by"] == "aram"
    assert str(data["granted"]) == "2026-12-23"
    assert str(data["expires"]) == "2027-12-22"
    assert data["status"] == "suspended"
    assert data["capability"] == "study.save"
    assert data["channel"] == "codex"
    assert data["max_operations"] == 8


def test_manifest_entries_with_and_without_earlier_validate() -> None:
    without = {"size": 12, "sha256": "a" * 64}
    assert manifest_entry_problems(without) == []
    with_earlier = {
        "size": 12,
        "sha256": "a" * 64,
        "earlier": [
            {
                "sha256": "b" * 64,
                "date": "2026-12-24",
                "pages": {"40": 43, "12": None},
            }
        ],
    }
    assert manifest_entry_problems(with_earlier) == []
    assert manifest_entry_problems(with_earlier, allow_earlier=False) != []


def test_manifest_earlier_refuses_page_zero() -> None:
    entry = lambda pages: {  # noqa: E731
        "size": 12,
        "sha256": "a" * 64,
        "earlier": [
            {"sha256": "b" * 64, "date": "2026-12-24", "pages": pages}
        ],
    }
    assert earlier_problems(entry({"0": 4})["earlier"])
    assert earlier_problems(entry({"4": 0})["earlier"])
    assert earlier_problems(entry({"4": True})["earlier"])
    assert not earlier_problems(entry({"4": None})["earlier"])


# ---------------------------------------------------------------- study.save




PAGE1 = (
    "Unique words alpha bravo charlie delta echo foxtrot golf hotel "
    "distinguish this page from every other page in this file. "
    "Expected value weights every outcome by its probability and sums them."
)
PAGE2 = (
    "This second page discusses conditional expectation and maximum "
    "likelihood with enough plain readable words for a verified quotation."
)
PAGE3 = (
    "A third page holds another explanation sentence with many letters so "
    "that the reader can treat it as readable text on a page."
)


def _write_diaeresis_pdf(path: Path) -> None:
    """A one-page PDF whose extractor text carries a spacing diaeresis ``f¨ur``."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    stream = (
        b"BT /F1 24 Tf 100 700 Td "
        b"(f\\250ur jedes x gesichert und viele weitere Worte auf dieser Seite) Tj ET"
    )
    objects.append(
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream
        + b"\nendstream"
    )
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding /WinAnsiEncoding >>"
    )
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF".encode()
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _study_repo(mini_repo: Path, *, permission: str = "active") -> tuple[Path, str, str]:
    concepts_path = mini_repo / "knowledge/concepts.yaml"
    data = yaml.safe_load(concepts_path.read_text(encoding="utf-8"))
    for concept in data["concepts"]:
        concept["domain_hints"] = ["mathematics"]
    concepts_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    sources_path = mini_repo / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"][0]["material"] = "material://source-demo-book"
    sources_path.write_text(yaml.safe_dump(sources, sort_keys=False), encoding="utf-8")
    pdf = mini_repo.parent / "materials/source-demo-book/lecture-01.pdf"
    write_minimal_pdf(pdf, [PAGE1, PAGE2, PAGE3, "tiny"])

    raw = pdf.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    manifest = {
        "schema_version": 1,
        "captured": "2026-10-01",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {
            "source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha}
        },
    }
    (mini_repo / "records/materials-manifest.yaml").write_text(
        render_manifest(manifest), encoding="utf-8"
    )
    permission_path = mini_repo / "system/contracts/delegations/study-agent.yaml"
    perm = yaml.safe_load(permission_path.read_text(encoding="utf-8"))
    perm["status"] = permission
    permission_path.write_text(yaml.safe_dump(perm, sort_keys=False), encoding="utf-8")
    return mini_repo, sha, sha[:12]


def _seal_and_submit(
    root: Path, payload: dict, key: str, *, channel: str = "codex",
    ingress: str = "study-chat", tmp_path: Path | None = None,
    capability: str = "study.save",
) -> tuple[int, str, str]:
    work = tmp_path or Path(tempfile.mkdtemp(prefix="study-save-"))
    work.mkdir(parents=True, exist_ok=True)
    payload_path = work / f"{key}.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    record = work / f"{key}-record.json"
    base = [
        "--root", str(root),
        "--capability", capability, "--payload", f"@{payload_path}",
        "--key", key, "--channel", channel,
        "--approval-kind", "operator-approval", "--guards", "auto",
        "--check-out", str(record),
    ]

    def run_tool(tool: str, argv: list[str], stdin_text: str | None = None):
        if ingress == "study-chat":
            token, digest = study_ingress.new_handshake()
            env = {**os.environ, study_ingress.HANDSHAKE_ENV: digest}
            return subprocess.run(
                [sys.executable, "-I", "-m", study_ingress.MODULE],
                input=study_ingress.request_text(token, tool, argv, stdin_text),
                capture_output=True, text=True, cwd=root, env=env, timeout=120,
            )
        if tool == "seal":
            return subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "tools/seal_envelope.py"),
                 "--root", str(root), *argv],
                capture_output=True, text=True, cwd=root, timeout=120,
            )
        raise AssertionError(tool)

    first = run_tool("seal", base)
    if first.returncode != 0:
        return first.returncode, first.stdout, first.stderr
    second = run_tool("seal", [
        "--root", str(root), "--capability", capability, "--key", key,
        "--channel", channel, "--approval-kind", "operator-approval",
        "--guards-from", str(record), "--submit",
    ])
    return second.returncode, second.stdout, second.stderr


def _explanation_item(prefix: str, **overrides: object) -> dict:
    item: dict = {
        "type": "explanation",
        "about": "Expected value",
        "also": ["Variance"],
        "kind": "intuition",
        "title": "Why two paths add",
        "shows": "why the expected value sums over all outcomes.",
        "needs": "the definition of expectation.",
        "leaves_out": "the proof for infinite support.",
        "text": "A short explanation in our own words.",
        "pages": [f"{prefix}:1"],
        "also_used": [f"{prefix}:2"],
    }
    item.update(overrides)
    return item


def test_study_save_example_payload_keeps_four_items(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    payload = {
        "run": "run-20261224-1a2b3c4d",
        "items": [
            _explanation_item(prefix),
            {
                "type": "connection", "from": "Variance", "kind": "motivates",
                "to": "Expected value", "reason": "variance uses the mean",
                "page": f"{prefix}:2",
                "quote": "conditional expectation and maximum likelihood",
            },
            {
                "type": "guess", "from": "Expected value", "kind": "contrasts-with",
                "to": "Variance", "reason": "seems connected",
            },
            {
                "type": "exercise", "about": "Expected value",
                "task": "Compute the expected value of a fair die.",
                "solution": "It is 3.5.", "solution_by": "agent",
                "origin": "agent", "place": "Demo Sheet", "number": "1",
            },
        ],
    }
    code, out, err = _seal_and_submit(root, payload, "study-example", tmp_path=tmp_path)
    assert code == 0, out + err
    result = json.loads(out)
    assert result["ok"] is True
    notes = sorted((root / "knowledge/notes/mathematics").glob("note-*.md"))
    new_ids = [n for n in notes if n.stem in result["result"]["created_ids"]]
    assert len(new_ids) == 2
    data = yaml.safe_load((root / "knowledge/concept-relations.yaml").read_text(encoding="utf-8"))
    assert any(r.get("context") == "variance uses the mean" for r in data["relations"])
    assert any(str(r.get("context", "")).startswith("Guess: ") for r in data["relations"])
    rec = sorted((root / "operations/transactions").glob("transaction-*.yaml"))[-1]
    receipt = yaml.safe_load(rec.read_text(encoding="utf-8"))
    assert receipt["metadata"]["run"]["id"] == "run-20261224-1a2b3c4d"
    assert len(receipt["metadata"]["run"]["items"]) == 4
    assert receipt["metadata"]["ingress"] == "study-chat"
    assert receipt["metadata"]["delegation_sha256"].startswith("sha256:")


def _refused(root: Path, payload: dict, key: str, tmp_path: Path, text: str) -> None:
    code, out, err = _seal_and_submit(root, payload, key, tmp_path=tmp_path)
    assert code != 0, out + err
    assert text in err, err


def test_study_save_refusals_word_for_word(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    explanation = _explanation_item(prefix)
    _refused(root, {"items": [{"type": "explanation", **{**explanation, "about": "Zufallswald"}}]},
             "bad-topic", tmp_path, 'no topic, lecture point or lecture is called "Zufallswald". Nearest:')
    _refused(root, {"items": [{
        "type": "connection", "from": "Variance", "kind": "requires",
        "to": "Expected value", "reason": "x", "page": f"{prefix}:2",
        "quote": "conditional expectation and maximum likelihood",
    }]}, "bad-requires", tmp_path,
        '"must know first" changes the order he studies in and needs a curating session. Choose a loose kind, or only say it.')
    long_reason = "x" * 140
    _refused(root, {"items": [{
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": long_reason, "page": f"{prefix}:2",
        "quote": "conditional expectation and maximum likelihood",
    }]}, "bad-long", tmp_path,
        "the reason has 140 characters, at most 120.")
    _refused(root, {"items": [{**explanation, "created": "2026-12-24"}]},
             "bad-program-field", tmp_path,
             '"created" is written by the program. Leave it out.')
    _refused(root, {"items": [{**explanation, "pages": [f"{prefix}:9"]}]},
             "bad-page", tmp_path, "lecture-01.pdf has 4 pages, not 9.")
    _refused(root, {"items": [{
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "x", "page": f"{prefix}:2",
        "quote": "zebra quokka narwhal axolotl capybara",
    }]}, "bad-quote", tmp_path,
        "these words are not on pdf p. 2 of Demo Book. Open the page and copy them exactly, at most 12 words.")
    _refused(root, {"items": [{
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "x", "page": f"{prefix}:4",
        "quote": "tiny page words",
    }]}, "bad-thin", tmp_path,
        "pdf p. 4 has no readable text, so the quote cannot be checked. Say the connection in the chat.")
    _refused(root, {"items": [{
        "type": "exercise", "about": "Expected value", "task": "Solve this.",
        "solution": None, "solution_by": None, "origin": "official",
        "place": "Sheet", "number": "1",
    }]}, "bad-origin", tmp_path,
        "this exercise is from someone else and may not go into the public store. Name its place in your answer.")
    _refused(root, {"items": [{
        "type": "exercise", "about": "Expected value", "task": "Solve this.",
        "solution": None, "solution_by": None, "origin": "unknown",
        "place": "Sheet", "number": "1",
    }]}, "bad-origin-unknown", tmp_path,
        'who wrote this exercise? Say "aram", "agent", "official" or "other". Unknown counts as "other".')


def test_study_save_quote_not_on_page_refuses_explanation_in_same_save(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    before = sorted((root / "knowledge/notes/mathematics").glob("note-*.md"))
    payload = {"items": [
        _explanation_item(prefix, title="Must not survive"),
        {
            "type": "connection", "from": "Variance", "kind": "motivates",
            "to": "Expected value", "reason": "x", "page": f"{prefix}:2",
            "quote": "zebra quokka narwhal axolotl capybara",
        },
    ]}
    code, out, err = _seal_and_submit(root, payload, "bad-quote-mixed", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "Not saved, item 2: these words are not on pdf p. 2 of Demo Book." in err
    assert sorted((root / "knowledge/notes/mathematics").glob("note-*.md")) == before


def test_study_save_pages_of_two_files_refused(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    second = root.parent / "materials/source-demo-book/lecture-02.pdf"
    write_minimal_pdf(second, [PAGE2, PAGE3, PAGE1, "tiny"])
    raw = second.read_bytes()
    sha2 = hashlib.sha256(raw).hexdigest()
    manifest_path = root / "records/materials-manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["source-demo-book/lecture-02.pdf"] = {"size": len(raw), "sha256": sha2}
    manifest["totals"] = {"files": 2, "bytes": manifest["totals"]["bytes"] + len(raw)}
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")
    item = _explanation_item(prefix, pages=[f"{prefix}:1", f"{sha2[:12]}:2"])
    _refused(root, {"items": [item]}, "two-files", tmp_path,
             'an explanation rests on one file. Put the other pages under "also_used".')


def test_study_save_rejected_relation_blocks_pair_every_direction_and_kind(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    rel_path = root / "knowledge/concept-relations.yaml"
    data = yaml.safe_load(rel_path.read_text(encoding="utf-8"))
    data["relations"].append({
        "from": "concept-expected-value", "type": "motivates",
        "to": "concept-variance", "status": "vetoed",
        "status_reason": "rejected by Aram",
    })
    rel_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    for direction, kind in (("Variance", "generalizes"), ("Expected value", "contrasts-with")):
        payload = {"items": [{
            "type": "connection", "from": direction, "kind": kind,
            "to": "Expected value" if direction == "Variance" else "Variance",
            "reason": "reason", "page": f"{prefix}:2",
            "quote": "conditional expectation and maximum likelihood",
        }]}
        _refused(root, payload, f"rejected-{kind}", tmp_path,
                 "Aram threw this out on ")


def test_study_save_accepts_quote_with_pdf_diaeresis_artifact(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _old_sha, _old_prefix = _study_repo(mini_repo)
    pdf = root.parent / "materials/source-demo-book/lecture-01.pdf"
    _write_diaeresis_pdf(pdf)
    raw = pdf.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    prefix = sha[:12]
    manifest = {
        "schema_version": 1,
        "captured": "2026-10-01",
        "totals": {"files": 1, "bytes": len(raw)},
        "files": {
            "source-demo-book/lecture-01.pdf": {"size": len(raw), "sha256": sha}
        },
    }
    (root / "records/materials-manifest.yaml").write_text(
        render_manifest(manifest), encoding="utf-8",
    )
    item = {
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "a quote with an umlaut",
        "page": f"{prefix}:1", "quote": "für jedes x gesichert",
    }
    code, out, err = _seal_and_submit(root, {"items": [item]}, "diaeresis-quote", tmp_path=tmp_path)
    assert code == 0, out + err


def test_study_save_older_error_stops_and_names_file(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    rel_path = root / "knowledge/concept-relations.yaml"
    data = yaml.safe_load(rel_path.read_text(encoding="utf-8"))
    data["relations"].append({
        "from": "concept-expected-value", "type": "motivates", "to": "concept-missing",
    })
    rel_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    code, out, err = _seal_and_submit(root, {"items": [_explanation_item(prefix)]}, "older-error", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "the check found an older error in " in err
    assert "Tell Aram; it cannot be repaired from here." in err
    assert "knowledge/concept-relations.yaml" in err


def test_study_save_wrong_entrance_refused(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(
        root, {"items": [_explanation_item(prefix)]}, "wrong-door",
        channel="operator", ingress="cli", tmp_path=tmp_path,
    )
    assert code != 0, out + err
    assert "study.save is only open to the study chat. In a work session use note.create or concept.relations.change." in err


def test_study_save_explanation_form_and_anchor(mini_repo: Path, tmp_path: Path) -> None:
    root, sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(
        root, {"items": [_explanation_item(prefix, pages=[f"{prefix}:1"])]},
        "form-check", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    result = json.loads(out)
    note_id = result["result"]["notes"][0]["id"]
    assert note_id == "note-expected-value-why-two-paths-add"
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    raw = note_path.read_text(encoding="utf-8")
    from learning_os.store.loader import parse_frontmatter

    meta, body = parse_frontmatter(raw, note_path)
    assert meta["role"] == "synthesis"
    assert meta["authorship"] == "operator-drafted"
    assert meta["state"] == "rough"
    assert meta["semantic_review"] == "unreviewed"
    assert meta["concepts"] == ["concept-expected-value", "concept-variance"]
    binding = meta["material_analysis"]
    assert binding["resolution"] == "resolved"
    assert binding["source_id"] == "source-demo-book"
    assert binding["material"] == "source-demo-book/lecture-01.pdf"
    assert binding["recorded_source_digest"] == sha
    assert binding["inspected_range"] == {"start": 1, "end": 1}
    assert binding["anchors"] == [{
        "topic": "concept-expected-value", "purpose": "intuition",
        "locator": "pdf p. 1",
    }]
    assert body.startswith("# Why two paths add\n\n- **Shows:** ")
    assert "- **Made by:** the agent, " in body
    assert "## Sources" in body
    assert "- **Pages:** Demo Book, lecture-01.pdf, [pdf p. 1]" in body
    assert "- **Also used:** Demo Book, pdf p. 2" in body
    assert f'file version {sha[:12]}' in body
    frozen = raw.encode("utf-8")[-int(binding["frozen_input_bytes"]):]
    assert hashlib.sha256(frozen).hexdigest() == binding["frozen_input_sha256"]


def test_study_save_scanned_page_does_not_claim_text(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    item = _explanation_item(prefix, title="Scanned slide", pages=[f"{prefix}:4"])
    code, out, err = _seal_and_submit(
        root, {"items": [item]}, "scanned-page", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    note_id = json.loads(out)["result"]["notes"][0]["id"]
    body = (root / "knowledge/notes/mathematics" / f"{note_id}.md").read_text(encoding="utf-8")
    assert "the page exists, its text cannot be read" in body
    assert "the pages exist and have text" not in body


def test_study_save_guess_is_aram_without_page(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    payload = {"items": [{
        "type": "guess", "from": "Expected value", "kind": "applies-in",
        "to": "Variance", "reason": "maybe it fits",
    }]}
    code, out, err = _seal_and_submit(root, payload, "guess-check", tmp_path=tmp_path)
    assert code == 0, out + err
    data = yaml.safe_load((root / "knowledge/concept-relations.yaml").read_text(encoding="utf-8"))
    row = [r for r in data["relations"] if r.get("context") == "Guess: maybe it fits"][0]
    assert row["origin"] == "aram"
    assert "evidence" not in row
    assert "source" not in row


def test_study_save_exercise_solution_form(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, _prefix = _study_repo(mini_repo)
    payload = {"items": [{
        "type": "exercise", "about": "Expected value",
        "task": "Compute the expectation of a fair die.",
        "solution": "It is 3.5.", "solution_by": "agent", "origin": "aram",
        "place": "Sheet 1", "number": "1",
    }]}
    code, out, err = _seal_and_submit(root, payload, "exercise-check", tmp_path=tmp_path)
    assert code == 0, out + err
    result = json.loads(out)
    note_id = result["result"]["notes"][0]["id"]
    raw = (root / "knowledge/notes/mathematics" / f"{note_id}.md").read_text(encoding="utf-8")
    from learning_os.store.loader import parse_frontmatter

    meta, body = parse_frontmatter(raw, root / "knowledge/notes/mathematics" / f"{note_id}.md")
    assert meta["role"] == "exercise-bank"
    assert "**A1.** Compute the expectation of a fair die." in body
    assert "> [!success]- Solution" in body
    assert "> Unchecked, by the agent. It is 3.5." in body

    payload2 = {"items": [{
        "type": "exercise", "about": "Expected value",
        "task": "A second task with no solution.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "Sheet 1", "number": "2",
    }]}
    code, out, err = _seal_and_submit(root, payload2, "exercise-none", tmp_path=tmp_path)
    assert code == 0, out + err
    note_id2 = json.loads(out)["result"]["notes"][0]["id"]
    raw2 = (root / "knowledge/notes/mathematics" / f"{note_id2}.md").read_text(encoding="utf-8")
    assert "> None recorded." in raw2


def test_study_save_lecture_point_when_no_topic_fits(mini_repo: Path, tmp_path: Path) -> None:
    from repo_builders import add_curriculum

    root, _sha, prefix = _study_repo(mini_repo)
    add_curriculum(root)
    unit_path = root / "curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml"
    unit = yaml.safe_load(unit_path.read_text(encoding="utf-8"))
    unit["knowledge_map"] = {
        "summary": "Expected value connects outcome values to their probabilities.",
        "nodes": [{
            "id": "knowledge-demo-expectation", "title": "Probability-weighted average",
            "summary": "Expectation weights every value by its probability.",
        }],
    }
    unit_path.write_text(yaml.safe_dump(unit, sort_keys=False), encoding="utf-8")
    item = _explanation_item(
        prefix, about="Probability-weighted average", also=[], pages=[f"{prefix}:1"],
    )
    code, out, err = _seal_and_submit(root, {"items": [item]}, "point-anchor", tmp_path=tmp_path)
    assert code == 0, out + err
    note_id = json.loads(out)["result"]["notes"][0]["id"]
    raw = (root / "knowledge/notes/cross-domain" / f"{note_id}.md").read_text(encoding="utf-8")
    from learning_os.store.loader import parse_frontmatter

    meta, _body = parse_frontmatter(raw, root / "knowledge/notes/cross-domain" / f"{note_id}.md")
    assert meta["material_analysis"]["anchors"][0]["topic"] == "knowledge-demo-expectation"
    assert "concepts" not in meta


def test_study_save_two_titles_same_pages_keep_two_notes(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first = _explanation_item(prefix, title="First explanation")
    second = _explanation_item(prefix, title="Second explanation")
    code, out, err = _seal_and_submit(root, {"items": [first]}, "two-a", tmp_path=tmp_path)
    assert code == 0, out + err
    code, out, err = _seal_and_submit(root, {"items": [second]}, "two-b", tmp_path=tmp_path)
    assert code == 0, out + err
    assert len(list((root / "knowledge/notes/mathematics").glob("note-expected-value-*.md"))) == 2


def test_study_save_duplicate_content_refused(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    payload = {"items": [_explanation_item(prefix)]}
    code, out, err = _seal_and_submit(root, payload, "dup-a", tmp_path=tmp_path)
    assert code == 0, out + err
    code, out, err = _seal_and_submit(root, payload, "dup-b", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "exists already" in err


def test_study_save_suspended_permission_refuses_door_but_normal_approval_works(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo, permission="suspended")
    payload = {"items": [_explanation_item(prefix)]}
    code, out, err = _seal_and_submit(root, payload, "suspended-door", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "the study-agent permission is not active" in err
    code, out, err = _seal_and_submit(
        root, payload, "suspended-normal", ingress="cli", tmp_path=tmp_path,
    )
    assert code == 0, out + err


def test_ingress_refusal_admits_study_and_approval_only() -> None:
    from learning_os.app.admission import ingress_refusal
    from learning_os.store.contracts.gateway import (
        INGRESS_CLI,
        INGRESS_KEEPER,
        INGRESS_STUDY_CHAT,
        INGRESS_UI,
    )

    for capability in ("study.save", "study.take-back"):
        assert ingress_refusal(INGRESS_STUDY_CHAT, "codex", capability, "operator-approval") is None
        assert ingress_refusal(INGRESS_CLI, "codex", capability, "operator-approval") is None
        assert ingress_refusal(INGRESS_CLI, "codex", capability, "direct-user-gesture")
        assert ingress_refusal(INGRESS_UI, "ui", capability, "direct-user-gesture")
        assert ingress_refusal(INGRESS_KEEPER, "system-task", capability, "operator-approval")
    assert ingress_refusal(INGRESS_STUDY_CHAT, "codex", "note.create", "operator-approval")
    assert ingress_refusal(INGRESS_STUDY_CHAT, "operator", "study.save", "operator-approval")
    assert ingress_refusal(INGRESS_STUDY_CHAT, "codex", "study.save", "direct-user-gesture")
