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
from repo_builders import run_los, write_minimal_pdf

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
        "other_language": "Zwei Wege addieren sich, weil jeder Ausgang mitzählt.",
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
        "these words are not on pdf p. 2 of Demo Book. Open the page and copy them exactly.")
    _refused(root, {"items": [{
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "x", "page": f"{prefix}:4",
        "quote": "tiny page words",
    }]}, "bad-thin", tmp_path,
        "pdf p. 4 has no readable text, so the quote cannot be checked. Say the connection in the chat.")
    _refused(root, {"items": [{
        "type": "exercise", "about": "Expected value", "task": "Solve this.",
        "solution": None, "solution_by": None, "origin": "someone",
        "place": "Sheet", "number": "1",
    }]}, "bad-origin", tmp_path,
        'who wrote this exercise? Say "aram", "agent", "official" or "other". Unknown counts as "other".')


def test_study_save_quote_length_is_free_above_three_words(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    connection = {
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "variance uses the mean", "page": f"{prefix}:2",
    }
    _refused(root, {"items": [{**connection, "quote": "maximum likelihood"}]},
             "quote-two-words", tmp_path,
             "a quote has 2 words; use at least 3 words from the page.")
    _refused(root, {"items": [{**connection, "quote": "conditional expectation " * 11}]},
             "quote-too-long", tmp_path, "characters, at most 240 can be stored.")
    whole = PAGE2.rstrip(".")
    assert len(whole.split()) > 12
    code, out, err = _seal_and_submit(
        root, {"items": [{**connection, "quote": whole}]}, "quote-whole", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    rows = yaml.safe_load(
        (root / "knowledge/concept-relations.yaml").read_text(encoding="utf-8")
    )["relations"]
    kept = next(row for row in rows if row.get("context") == "variance uses the mean")
    assert kept["evidence"][0]["quote"] == whole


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
    # The library is validated at the save, so the save says it, not the check before it.
    assert code != 0, out + err
    reason = json.loads(out)["error"]["message"]
    assert "the check found an older error in knowledge/concept-relations.yaml" in reason
    assert "Tell Aram; it cannot be repaired from here." in reason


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


def test_study_save_asks_how_a_text_stands_to_what_he_has(mini_repo: Path, tmp_path: Path) -> None:
    """Nothing is kept twice, and a disagreement stays with both sides and its reason."""
    from learning_os.domain import note_form

    root, _sha, prefix = _study_repo(mini_repo)

    def save(key: str, **changes: object) -> tuple[int, str, str]:
        item = _explanation_item(prefix, **changes)
        return _seal_and_submit(root, {"items": [item]}, key, tmp_path=tmp_path)

    code, out, err = save("study-first", text="Dividing the squared deviations by n gives a biased variance.")
    assert code == 0, out + err
    kept = json.loads(out)["result"]["created_ids"][0]

    closer = {
        "title": "The variance with n minus one", "shows": "why dividing by n gives a biased variance.",
        "text": "Dividing the squared deviations by n minus one removes the bias.", "also": [],
        "about": "Variance",
    }
    code, _out, err = save("study-near", **closer)
    assert code != 0 and "compared names none of the notes that come closest" in err and kept in err
    code, _out, err = save("study-same", **closer, compared=[{"with": kept, "says": "same"}])
    assert code != 0 and "Save nothing and name it" in err
    code, _out, err = save("study-no-why", **closer, compared=[{"with": kept, "says": "other convention"}])
    assert code != 0 and "say in one sentence why" in err

    code, _out, err = save("study-one-language", **closer, other_language="Why dividing by n is biased.")
    assert code != 0 and "in the same language as shows" in err

    why = "There n divides, here n minus one."
    older = next(root.rglob(f"{kept}.md"))
    before = older.read_bytes()
    code, out, err = save(
        "study-disagrees", **closer, compared=[{"with": kept, "says": "other convention", "why": why}],
    )
    assert code == 0, out + err
    assert older.read_bytes() == before
    note = root / json.loads(out)["result"]["notes"][0]["path"]
    body = note.read_text(encoding="utf-8").split("---\n", 2)[2].strip()
    line = f"[Why two paths add]({kept}.md), other convention: {why}"
    assert note_form.disagreements(body) == [line] and note_form.check(body) == []
    # Seen from both sides: the second topic belongs only to the older explanation.
    for topic in ("Variance", "Expected value"):
        shown = run_los(root, "inspect", topic, "--text")
        assert f"Why two paths add, other convention: {why}" in shown.stdout, shown.stderr

    # A note may have many topics: the line shows only under the one its reason names.
    code, out, err = save(
        "study-named-topic", title="A page that is wrong", text="The printed number cannot be right.",
        compared=[{"with": kept, "says": "unrelated"}, {
            "with": f"{prefix}:2", "says": "mistake in a source", "why": "The variance there is negative.",
        }],
    )
    assert code == 0, out + err
    for topic, times in (("Variance", 1), ("Expected value", 0)):
        assert run_los(root, "inspect", topic, "--text").stdout.count("The variance there is negative.") == times


def test_study_save_two_titles_same_pages_keep_two_notes(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first = _explanation_item(prefix, title="First explanation")
    second = _explanation_item(
        prefix, title="Second explanation",
        compared=[{"with": "note-expected-value-first-explanation", "says": "adds"}],
    )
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


def test_study_save_refuses_non_contiguous_pages(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    before = sorted((root / "knowledge/notes/mathematics").glob("note-*.md"))
    payload = {"items": [
        _explanation_item(prefix, pages=[f"{prefix}:1", f"{prefix}:3"]),
    ]}
    code, out, err = _seal_and_submit(root, payload, "noncontig", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "one continuous page range" in err
    assert sorted((root / "knowledge/notes/mathematics").glob("note-*.md")) == before


def test_study_save_exercise_keeps_structured_provenance_without_task_duplicate(
    mini_repo: Path, tmp_path: Path,
) -> None:

    from learning_os.domain.practice import exercise_provenance, extract_items
    from learning_os.store.loader import parse_frontmatter

    root, _sha, _prefix = _study_repo(mini_repo)
    payload = {"items": [{
        "type": "exercise", "about": "Expected value",
        "task": "Compute the expectation of a fair die.",
        "solution": "It is 3.5.", "solution_by": "agent", "origin": "aram",
        "place": "Sheet 1", "number": "1",
    }]}
    code, out, err = _seal_and_submit(root, payload, "ex-provenance", tmp_path=tmp_path)
    assert code == 0, out + err
    note_id = json.loads(out)["result"]["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    meta, body = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    provenance = exercise_provenance(body)
    assert provenance["origin"] == "aram"
    assert provenance["solution_by"] == "agent"
    assert provenance["place"] == "Sheet 1"
    assert provenance["about"] == "concept-expected-value"
    marker = next(
        line for line in body.splitlines() if line.startswith("<!-- learningos-exercise:")
    )
    assert "fair die" not in marker
    assert meta["authorship"] == "mixed"
    extracted = extract_items(note_id, "exercise-bank", body)
    assert extracted.items[0].prompt == "**A1.** Compute the expectation of a fair die."
    assert "It is 3.5." in extracted.items[0].solution


def test_study_save_legacy_exercise_participates_in_duplicate_and_rejection(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import yaml as _yaml

    root, _sha, _prefix = _study_repo(mini_repo)
    legacy = root / "knowledge/notes/mathematics/note-legacy-bank.md"
    legacy.write_text(
        "---\n"
        "id: note-legacy-bank\n"
        "type: note\n"
        "title: Legacy bank\n"
        "created: '2026-01-01'\n"
        "role: exercise-bank\n"
        "state: evolving\n"
        "authorship: operator-drafted\n"
        "semantic_review: unreviewed\n"
        "---\n\n"
        "**A1.** Prove the legacy claim.\n\n"
        "<details><summary>Solution</summary>\nAnswer.\n</details>\n",
        encoding="utf-8",
    )
    duplicate = {"items": [{
        "type": "exercise", "about": "Expected value",
        "task": "Prove the legacy claim.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "New Sheet", "number": "8",
    }]}
    code, out, err = _seal_and_submit(root, duplicate, "legacy-dup", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "this exercise exists already as note-legacy-bank." in err
    # A rejected legacy exercise also blocks the same text.
    data = _yaml.safe_load(legacy.read_text(encoding="utf-8").split("---\n", 2)[1])
    data["state"] = "deprecated"
    data["semantic_review"] = "user-reviewed"
    legacy.write_text(
        "---\n" + _yaml.safe_dump(data, sort_keys=False) + "---\n\n" +
        legacy.read_text(encoding="utf-8").split("---\n", 2)[2].lstrip("\n"),
        encoding="utf-8",
    )
    code, out, err = _seal_and_submit(root, duplicate, "legacy-rejected", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "Aram threw this out on " in err


def test_study_save_duplicate_task_with_different_location_refused(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, _prefix = _study_repo(mini_repo)
    first = {"items": [{
        "type": "exercise", "about": "Expected value", "task": "Show the claim.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "Sheet 1", "number": "1",
    }]}
    code, out, err = _seal_and_submit(root, first, "ex-dup-a", tmp_path=tmp_path)
    assert code == 0, out + err
    second = {"items": [{
        "type": "exercise", "about": "Expected value", "task": "Show the claim.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "Sheet 9", "number": "9",
    }]}
    code, out, err = _seal_and_submit(root, second, "ex-dup-b", tmp_path=tmp_path)
    assert code != 0, out + err
    assert "this exercise exists already" in err


def test_study_explanation_revision_keeps_evidence_and_undo_preserves_it(
    mini_repo: Path, tmp_path: Path,
) -> None:
    from gateway_helpers import approved_v2_call, file_sha256

    from learning_os.domain.note_form import check as note_check
    from learning_os.store.codec import render_exact_note
    from learning_os.store.loader import parse_frontmatter

    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(
        root, {"run": "run-20261224-12345678", "items": [_explanation_item(prefix)]},
        "rev-save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    note_id = json.loads(out)["result"]["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    original = note_path.read_bytes()
    meta, body = parse_frontmatter(original.decode("utf-8"), note_path)
    original_binding = dict(meta["material_analysis"])
    original_fp = original_binding["frozen_input_sha256"]
    new_body = body.replace(
        "A short explanation in our own words.", "A revised explanation in our own words."
    ).rstrip() + f"\n- **History:** agent version {original_fp}\n"
    new_bytes = new_body.encode("utf-8")
    new_meta = dict(meta)
    new_meta["material_analysis"] = {
        **original_binding,
        "frozen_input_sha256": hashlib.sha256(new_bytes).hexdigest(),
        "frozen_input_bytes": len(new_bytes),
    }
    new_meta["authorship"] = "mixed"
    revised = tmp_path / "revised.md"
    revised.write_bytes(render_exact_note(new_meta, new_bytes))
    assert note_check(new_body) == [] or "History" not in " ".join(note_check(new_body))
    proc = approved_v2_call(
        root, capability="note.revise",
        payload={
            "note_id": note_id, "file": str(revised),
            "file_sha256": file_sha256(revised),
        },
        artifact_ids=[note_id], idempotency_key="rev-apply",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    revised_meta, revised_body = parse_frontmatter(
        note_path.read_text(encoding="utf-8"), note_path,
    )
    assert revised_meta["authorship"] == "mixed"
    assert revised_meta["material_analysis"]["recorded_source_digest"] == \
        original_binding["recorded_source_digest"]
    assert revised_meta["material_analysis"]["inspected_range"] == \
        original_binding["inspected_range"]
    assert revised_meta["material_analysis"]["anchors"] == original_binding["anchors"]
    assert f"agent version {original_fp}" in revised_body
    stored_tail = note_path.read_bytes()[-revised_meta["material_analysis"]["frozen_input_bytes"]:]
    assert hashlib.sha256(stored_tail).hexdigest() == \
        revised_meta["material_analysis"]["frozen_input_sha256"]
    # Undo of the original run sees the note changed and keeps the revision.
    code, out, err = _seal_and_submit(
        root, {"run": "run-20261224-12345678", "run_id": "run-20261224-87654321"},
        "rev-take", tmp_path=tmp_path, capability="study.take-back",
    )
    assert code != 0 and "nothing to take back" in err, out + err
    kept = __import__("subprocess").run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "tools/los.py"),
         "--root", str(root), "study-kept", "--text"],
        capture_output=True, text=True, check=False,
    )
    assert kept.returncode == 0 and "Stays if taken back:" in kept.stdout
    assert note_id in kept.stdout
    kept_meta, _ = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    assert kept_meta["state"] == "rough"
    receipt = sorted((root / "operations/transactions").glob("transaction-*.yaml"))[0]
    import yaml as _yaml

    run_receipt = _yaml.safe_load(receipt.read_text(encoding="utf-8"))
    assert run_receipt["metadata"]["run"]["items"][0]["sha256"] == hashlib.sha256(original).hexdigest()


def test_study_explanation_revision_requires_history_and_authorship_change(
    mini_repo: Path, tmp_path: Path,
) -> None:
    from gateway_helpers import approved_v2_call, file_sha256

    from learning_os.store.codec import render_exact_note
    from learning_os.store.loader import parse_frontmatter

    root, _sha, prefix = _study_repo(mini_repo)
    code, out, err = _seal_and_submit(
        root, {"items": [_explanation_item(prefix)]}, "rev-refuse-save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    note_id = json.loads(out)["result"]["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    meta, body = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    binding = dict(meta["material_analysis"])
    new_body = body.replace(
        "A short explanation in our own words.", "Another revision in our own words."
    ).rstrip() + "\n"
    new_bytes = new_body.encode("utf-8")
    bad_meta = dict(meta)
    bad_meta["material_analysis"] = {
        **binding,
        "frozen_input_sha256": hashlib.sha256(new_bytes).hexdigest(),
        "frozen_input_bytes": len(new_bytes),
    }
    # Still operator-drafted and no History line: refused.
    revised = tmp_path / "bad-rev.md"
    revised.write_bytes(render_exact_note(bad_meta, new_bytes))
    proc = approved_v2_call(
        root, capability="note.revise",
        payload={"note_id": note_id, "file": str(revised),
                 "file_sha256": file_sha256(revised)},
        artifact_ids=[note_id], idempotency_key="rev-bad",
    )
    assert proc.returncode != 0
    assert "History line" in proc.stdout + proc.stderr
    # History alone is not enough; authorship must distinguish the revision.
    new_meta = dict(bad_meta)
    new_meta["authorship"] = "mixed"
    with_history = new_body.rstrip() + f"\n- **History:** agent version {binding['frozen_input_sha256']}\n"
    bytes_with = with_history.encode("utf-8")
    new_meta["material_analysis"] = {
        **binding,
        "frozen_input_sha256": hashlib.sha256(bytes_with).hexdigest(),
        "frozen_input_bytes": len(bytes_with),
    }
    revised2 = tmp_path / "bad-rev2.md"
    revised2.write_bytes(render_exact_note(new_meta, bytes_with))
    proc2 = approved_v2_call(
        root, capability="note.revise",
        payload={"note_id": note_id, "file": str(revised2),
                 "file_sha256": file_sha256(revised2)},
        artifact_ids=[note_id], idempotency_key="rev-bad2",
    )
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr


def test_study_permission_state_reports_malformed_and_enforces_same_shape(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import yaml as _yaml

    from learning_os.app.handlers.study import study_permission_state

    root, _sha, prefix = _study_repo(mini_repo)
    path = root / "system/contracts/delegations/study-agent.yaml"
    perm = _yaml.safe_load(path.read_text(encoding="utf-8"))
    for bad in ({"delegate": "someone-else"}, {"max_operations": 0},
                {"capability": "note.create"}, {"channel": "operator"}):
        data = {**perm, **bad}
        path.write_text(_yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        assert study_permission_state(root)["state"] == "malformed", bad
        code, out, err = _seal_and_submit(
            root, {"items": [_explanation_item(prefix)]}, f"perm-{len(bad)}",
            tmp_path=tmp_path,
        )
        assert code != 0 and "study-agent permission is not active" in err, bad


def _study_chat_seal(root: Path, args: list[str]):
    from learning_os.adapters import study_ingress

    token, digest = study_ingress.new_handshake()
    env = {**os.environ, study_ingress.HANDSHAKE_ENV: digest}
    return subprocess.run(
        [sys.executable, "-I", "-m", study_ingress.MODULE],
        input=study_ingress.request_text(token, "seal", ["--root", str(root), *args], None),
        capture_output=True, text=True, cwd=root, env=env, timeout=120,
    )


def test_study_permission_revocation_between_preparation_and_submission_refuses(
    mini_repo: Path, tmp_path: Path,
) -> None:
    import yaml as _yaml

    root, _sha, prefix = _study_repo(mini_repo)
    payload_path = tmp_path / "revoke.json"
    payload_path.write_text(json.dumps({"items": [_explanation_item(prefix)]}), encoding="utf-8")
    record = tmp_path / "revoke-record.json"
    base = [
        "--capability", "study.save", "--payload", f"@{payload_path}",
        "--key", "revoke-between", "--channel", "codex",
        "--approval-kind", "operator-approval", "--guards", "auto",
        "--check-out", str(record),
    ]
    checked = _study_chat_seal(root, base)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    perm_path = root / "system/contracts/delegations/study-agent.yaml"
    perm = _yaml.safe_load(perm_path.read_text(encoding="utf-8"))
    perm_path.write_text(_yaml.safe_dump({**perm, "status": "suspended"}, sort_keys=False),
                         encoding="utf-8")
    submitted = _study_chat_seal(root, [
        "--capability", "study.save", "--key", "revoke-between",
        "--channel", "codex", "--approval-kind", "operator-approval",
        "--guards-from", str(record), "--submit",
    ])
    assert submitted.returncode != 0
    combined = submitted.stdout + submitted.stderr
    assert (
        "study-agent permission is not active" in combined
        or "STALE_SNAPSHOT" in combined
        or "snapshot" in combined.lower()
    )
    assert len(list((root / "operations/transactions").glob("transaction-*.yaml"))) == 0


def test_study_permission_revocation_at_transaction_boundary_rolls_back(
    mini_repo: Path, tmp_path: Path, monkeypatch,
) -> None:
    import yaml as _yaml
    from gateway_helpers import approved_v2_envelope, request_artifact_id

    from learning_os.app import pipeline as pipeline_module
    from learning_os.store.contracts.capability_catalog import command_definitions
    from learning_os.store.contracts.gateway import INGRESS_STUDY_CHAT, intent_sha256
    from learning_os.store.diagnostics import tracer as diag_tracer
    from learning_os.store.diagnostics.store import bind_store
    from learning_os.store.transactions import TransactionService

    root, _sha, prefix = _study_repo(mini_repo)
    key = "revoke-inflight"
    artifact = request_artifact_id("study.save", key)
    envelope = approved_v2_envelope(
        root, capability="study.save",
        payload={"items": [_explanation_item(prefix)]},
        artifact_ids=[artifact, "note-expected-value-why-two-paths-add"],
        idempotency_key=key,
    )
    envelope["channel"] = "codex"
    envelope["approval"]["subject_sha256"] = intent_sha256(envelope)
    perm_path = root / "system/contracts/delegations/study-agent.yaml"
    perm = _yaml.safe_load(perm_path.read_text(encoding="utf-8"))
    real_write_receipt = TransactionService._write_receipt

    def flip_then_write(self, run, metadata):
        perm_path.write_text(
            _yaml.safe_dump({**perm, "status": "suspended"}, sort_keys=False),
            encoding="utf-8",
        )
        return real_write_receipt(self, run, metadata)

    monkeypatch.setattr(TransactionService, "_write_receipt", flip_then_write)
    bind_store(root)
    outcome = pipeline_module.run_gateway(
        root, envelope, requested="study.save",
        definitions=command_definitions(root),
        attempt=diag_tracer.begin_attempt({"capability": "study.save"}),
        replay_only=False, ingress=INGRESS_STUDY_CHAT,
    )
    assert outcome.exit_code != 0
    assert "study-agent permission changed" in outcome.stderr or \
        "study-agent permission changed" in outcome.stdout
    assert list((root / "operations/transactions").glob("transaction-*.yaml")) == []
    assert not (root / "knowledge/notes/mathematics/note-expected-value-why-two-paths-add.md").exists()


def test_study_item_contract_has_one_owner(mini_repo: Path, tmp_path: Path, repo_root: Path) -> None:
    """The chat form, the request schema and the handler read one item contract."""
    import re

    from learning_os.app.handlers.study import _validate_item_form
    from learning_os.domain import note_form, study_items

    form = json.loads((
        repo_root / "tools/learning_os/adapters/obsidian_chat_proposals/study.save.schema.json"
    ).read_text(encoding="utf-8"))
    assert form["description"] == study_items.SAVE_FORM_DESCRIPTION
    items = form["properties"]["items"]
    assert (items["minItems"], items["maxItems"]) == (1, study_items.MAX_ITEMS)
    assert items["items"]["properties"]["type"]["enum"] == list(study_items.ITEM_TYPES)

    named = {
        kind: frozenset(field.strip() for field in fields.split(","))
        for kind, fields in re.findall(r"(\w+) \{([^}]+)\}", form["description"])
    }
    assert named == study_items.ITEM_FIELDS
    assert set(study_items.ITEM_FIELDS) == set(study_items.ITEM_TYPES)
    for fields in study_items.ITEM_FIELDS.values():
        assert not fields & study_items.PROGRAM_WRITTEN_FIELDS
    listed = re.search(r"explanation kind one of ([^;]+);", form["description"])
    assert listed and frozenset(listed.group(1).split(", ")) == study_items.EXPLANATION_KINDS
    loose_listed = re.search(r"connection kind one of ([^(]+)\(loose only", form["description"])
    assert loose_listed and frozenset(loose_listed.group(1).strip().split(", ")) == study_items.LOOSE_RELATION_KINDS
    from learning_os.domain.relations import MAX_QUOTE_CHARS
    for field_name, limit_val in (*study_items.LIMITS.items(), ("quote", MAX_QUOTE_CHARS)):
        assert f"{field_name} {limit_val}" in form["description"]

    request = json.loads(
        (repo_root / "system/schema/requests/study.save.schema.json").read_text(encoding="utf-8")
    )
    assert request["required"] == form["required"]
    assert f"1 to {study_items.MAX_ITEMS} study items" in request["properties"]["items"]["description"]
    delegation = yaml.safe_load(
        (repo_root / "system/contracts/delegations/study-agent.yaml").read_text(encoding="utf-8")
    )
    assert delegation["max_operations"] == study_items.MAX_ITEMS

    relations = json.loads(
        (repo_root / "system/schema/concept-relations.schema.json").read_text(encoding="utf-8")
    )
    stored_kinds = relations["properties"]["relations"]["items"]["properties"]["type"]["enum"]
    # `equivalent-to` stays readable for old rows; FILING 6 offers it to nobody.
    assert study_items.LOOSE_RELATION_KINDS | {"requires", "equivalent-to"} == set(stored_kinds)

    for field, head in (("shows", "Shows"), ("needs", "Needs"), ("leaves_out", "Leaves out")):
        assert study_items.LIMITS[field] == note_form.LIMIT[head]
    for example in form["examples"]:
        for item in example["items"]:
            _validate_item_form(dict(item), 1, 1)

    root, _sha, prefix = _study_repo(mini_repo)
    for field in ("title", "shows", "needs", "leaves_out", "text"):
        limit = study_items.LIMITS[field]
        _refused(
            root, {"items": [_explanation_item(prefix, **{field: "x" * (limit + 1)})]},
            f"limit-{field}", tmp_path, f"at most {limit}.",
        )
    _refused(
        root, {"items": [_explanation_item(prefix)] * (study_items.MAX_ITEMS + 1)},
        "limit-items", tmp_path, f"a save holds 1 to {study_items.MAX_ITEMS} items.",
    )


def test_study_save_cites_sibling_folder_pdf_of_subfolder_registered_source(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """A directory source registered at material://<id>/lecture-slides also owns
    unclaimed sibling PDFs under material://<id>/ (such as exercise-slides/), while
    another source's explicitly registered subfolder stays owned by that source."""
    root, _sha, _prefix = _study_repo(mini_repo)
    materials = root.parent / "materials"
    src_dir = materials / "source-demo-book"
    (src_dir / "lecture-slides").mkdir(parents=True, exist_ok=True)
    (src_dir / "exercise-slides").mkdir(parents=True, exist_ok=True)
    (src_dir / "other-slides").mkdir(parents=True, exist_ok=True)
    pdf_bytes = (src_dir / "lecture-01.pdf").read_bytes()
    (src_dir / "lecture-slides" / "vl01.pdf").write_bytes(pdf_bytes)
    uebung = src_dir / "exercise-slides" / "Uebung10.pdf"
    uebung.write_bytes(pdf_bytes + b"\n% sibling exercise slide\n")
    uebung_sha = hashlib.sha256(uebung.read_bytes()).hexdigest()
    uebung_prefix = uebung_sha[:12]
    other_pdf = src_dir / "other-slides" / "extra.pdf"
    other_pdf.write_bytes(pdf_bytes + b"\n% explicitly owned by other source\n")

    sources_path = root / "sources/sources.yaml"
    sources_data = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    for row in sources_data["sources"]:
        if row.get("id") == "source-demo-book":
            row["material"] = "material://source-demo-book/lecture-slides"
    other_source = dict(sources_data["sources"][0])
    other_source.update({
        "id": "source-other-slides",
        "title": "Other Slides",
        "type": "lecture",
        "material": "material://source-demo-book/other-slides",
    })
    sources_data["sources"].append(other_source)
    sources_path.write_text(yaml.safe_dump(sources_data, sort_keys=False), encoding="utf-8")

    manifest_path = root / "records/materials-manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["source-demo-book/exercise-slides/Uebung10.pdf"] = {
        "sha256": uebung_sha,
        "size": uebung.stat().st_size,
    }
    manifest["files"]["source-demo-book/other-slides/extra.pdf"] = {
        "sha256": hashlib.sha256(other_pdf.read_bytes()).hexdigest(),
        "size": other_pdf.stat().st_size,
    }
    manifest_path.write_text(render_manifest(manifest), encoding="utf-8")

    from learning_os.store.loading import load_repo
    from learning_os.store.materials.handles import material_owners

    owners = material_owners(load_repo(root))
    assert owners["source-demo-book/exercise-slides/Uebung10.pdf"] == ("source-demo-book",)
    assert owners["source-demo-book/other-slides/extra.pdf"] == ("source-other-slides",)

    expl = _explanation_item(uebung_prefix, pages=[f"{uebung_prefix}:2"], also_used=[f"{uebung_prefix}:3"])
    conn = {
        "type": "connection",
        "from": "Expected value",
        "kind": "motivates",
        "to": "Variance",
        "reason": "Conditional expectation motivates variance on the exercise slide.",
        "page": f"{uebung_prefix}:2",
        "quote": "conditional expectation and maximum likelihood",
    }
    code, out, err = _seal_and_submit(root, {"items": [expl, conn]}, "sibling-pdf-save", tmp_path=tmp_path)
    assert code == 0, out + err
    result = json.loads(out)["result"]
    assert any(n["type"] == "explanation" for n in result["notes"])
    assert len(result["connections"]) == 1


def test_rejection_day_reads_the_newest_matching_receipt_only(tmp_path: Path, monkeypatch) -> None:
    from learning_os.app.handlers import study

    folder = tmp_path / "operations" / "transactions"
    folder.mkdir(parents=True)
    for day in range(1, 21):
        touched = "note-thrown-out" if day in (4, 9) else f"note-other-{day}"
        (folder / f"transaction-202612{day:02d}-090000-000.yaml").write_text(
            yaml.safe_dump({
                "committed_at": f"2026-12-{day:02d}T09:00:00+01:00",
                "metadata": {"updated_ids": [touched]},
            }), encoding="utf-8",
        )
    parsed: list[str] = []
    real = study.yaml.safe_load
    monkeypatch.setattr(study.yaml, "safe_load", lambda text: parsed.append(text) or real(text))
    assert study._receipt_day_for(tmp_path, ["note-thrown-out"]) == "2026-12-09"
    assert len(parsed) == 1


def test_study_save_names_a_changed_or_missing_evidence_file(mini_repo: Path, tmp_path: Path) -> None:
    root, sha, prefix = _study_repo(mini_repo)
    manifest = yaml.safe_load((root / "records/materials-manifest.yaml").read_text(encoding="utf-8"))
    relative = next(rel for rel, row in manifest["files"].items() if row["sha256"] == sha)
    book = root.parent / "materials" / relative
    original = book.read_bytes()
    payload = {"items": [_explanation_item(prefix)]}
    book.write_bytes(original + b"\n% edited after indexing\n")
    _refused(root, payload, "changed-file", tmp_path, "changed since it was indexed; open it again.")
    book.unlink()
    _refused(root, payload, "gone-file", tmp_path, f"the file for {prefix} cannot be read")


def test_comparison_accepts_topic_match_hidden_by_unrelated_paths(tmp_path: Path) -> None:
    """A cross-domain word collision must neither bury the requested topic nor waive comparison."""
    import pytest

    from learning_os.app.handlers.study import _check_compared
    from learning_os.derive.retention import closest_passages, comparable_notes
    from learning_os.domain.failures import WriteRefused
    from learning_os.domain.snapshot import Note, Repo

    repo = Repo(root=tmp_path)
    for i in range(7):
        key = f"note-graph-{i}"
        repo.notes[key] = Note(key, tmp_path, {"concepts": ["concept-graphs"]},
                               "Pfade addieren Wege Kettenregel paths add parallel contributions.")
    repo.notes["note-other"] = Note("note-other", tmp_path, {}, "Weather forecast.")
    item = _explanation_item(
        "123456789abc", title="Pfade addieren", shows="Die Kettenregel addiert parallele Pfade.",
        other_language="The contributions of parallel paths add.", text="Pfade addieren.",
    )
    for meta in ({"concepts": ["concept-calculus"]},
                 {"material_analysis": {"anchors": [{"topic": "concept-calculus"}]}}):
        repo.notes["note-rule"] = Note("note-rule", tmp_path, meta, "Kettenregel and derivatives.")
        claim = "\n".join((item["title"], item["shows"], item["other_language"]))
        assert all(p["id"].startswith("note-graph") for p in closest_passages(comparable_notes(repo), claim))

        def check(note, topic="concept-calculus"):
            item["compared"] = [{"with": note, "says": "adds"}] if note else []
            return _check_compared(repo, None, item, 1, 1, about=topic)

        for note in (None, "note-other"):
            with pytest.raises(WriteRefused) as refused:
                check(note)
            reason = str(refused.value)
            assert reason.index("note-rule") < reason.index("note-graph")
        assert check("note-rule") == []
        assert check("note-graph-0") == []
        with pytest.raises(WriteRefused, match="compared names none"):
            check("note-rule", "concept-unrelated")
        meta["state"] = "deprecated"
        with pytest.raises(WriteRefused, match="compared names none"):
            check("note-rule")


def test_study_preview_and_envelope_share_one_guarded_check(mini_repo: Path, tmp_path: Path) -> None:
    import time

    root, _, prefix = _study_repo(mini_repo)
    spec = {"items": [_explanation_item(prefix)], "run": "run-20261227-00000001"}
    path = tmp_path / "items.json"
    path.write_text(json.dumps(spec))
    record, envelope = tmp_path / "checked.json", tmp_path / "sealed.json"
    start = time.perf_counter()
    outcome = _study_chat_seal(root, [
        "--capability", "study.save", "--payload", f"@{path}",
        "--key", "single-pass", "--channel", "codex", "--approval-kind", "operator-approval",
        "--guards", "auto", "--check-out", str(record), "--out", str(envelope),
    ])
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    checked = json.loads(record.read_text())
    sealed = json.loads(envelope.read_text())
    assert checked["study_preview"]["notes"][0]["id"]
    assert checked["expected_snapshot"] == sealed["expected_snapshot"]
    assert checked["expected_revisions"] == sealed["expected_revisions"]
    assert sealed["payload"] == spec and "study_preview" not in sealed
    assert record.stat().st_mode & 0o077 == 0
    before_submit = time.perf_counter()
    token, digest = study_ingress.new_handshake()
    saved = subprocess.run(
        [sys.executable, "-I", "-m", study_ingress.MODULE],
        input=study_ingress.request_text(token, "capability", [
            "--root", str(root), "capability", "study.save", "--payload-file", "-",
        ], envelope.read_text()),
        capture_output=True, text=True, cwd=root,
        env={**os.environ, study_ingress.HANDSHAKE_ENV: digest}, timeout=120,
    )
    end = time.perf_counter()
    assert saved.returncode == 0, saved.stdout + saved.stderr
    assert checked["study_preview"]["notes"][0]["id"] in saved.stdout
    print(f"mini study.save check+seal {before_submit-start:.3f}s submit {end-before_submit:.3f}s total {end-start:.3f}s")
