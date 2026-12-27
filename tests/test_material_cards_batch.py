"""I-4 bounded multi-card read: exact versions, order, duplicates and compact projection."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from repo_builders import LOS, add_curriculum, write_minimal_pdf

from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.materials.reading_cards import store_root

A = "aaaaaaaa-1111-4111-8111-111111111111"
B = "bbbbbbbb-2222-4222-8222-222222222222"
BOOK = "_unsorted/review/book.pdf"
NOW = "2026-11-12T10:00:00+01:00"


def _los(root: Path, *args: str, now: str = NOW) -> subprocess.CompletedProcess:
    observations = root.parent / f".obs-{hashlib.sha256(now.encode()).hexdigest()[:8]}.json"
    observations.write_text(json.dumps({"now": now}), encoding="utf-8")
    env = dict(os.environ, LOS_OBSERVATIONS=str(observations))
    return subprocess.run([sys.executable, str(LOS), "--root", str(root), *args],
                          capture_output=True, text=True, env=env, timeout=120)


def _ok(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _refused(result: subprocess.CompletedProcess, needle: str) -> str:
    assert result.returncode != 0, result.stdout
    text = result.stdout + result.stderr
    assert needle in text, text
    return text


def _card(paraphrase: str, page: int = 2, **extra: object) -> str:
    value: dict[str, object] = {
        "paraphrase": paraphrase,
        "kinds": ["statement"],
        "pointers": [{"page": page, "kind": "statement", "label": f"page {page} claim"}],
        "concepts": ["concept-variance", "concept-not-registered"],
        "when_useful": "Use when a bound is needed from variance.",
    }
    value.update(extra)
    return json.dumps(value)


def _read(root: Path, session: str, pages: str) -> dict:
    return _ok(_los(root, "material-study-span", "--material", BOOK, "--pages", pages,
                    "--extract", "--session", session))


def _entry(study: dict, index: int = 0) -> str:
    return study["study"]["reads"][index]["entry"]


def _settle(root: Path, session: str, entry: str, card: str) -> dict:
    return _ok(_los(root, "material-card-settle", entry, "--card", card,
                    "--session", session))


def _batch(root: Path, session: str, *args: str) -> subprocess.CompletedProcess:
    return _los(root, "material-cards", "--session", session, *args)


def _fixture(root: Path) -> Path:
    add_curriculum(root)
    write_minimal_pdf(root.parent / "materials" / BOOK,
                      [f"page {n} on Bayes and evidence" for n in range(1, 13)])
    a1 = _entry(_read(root, A, "pdf p. 2"))
    a2 = _entry(_read(root, A, "pdf p. 3"))
    b1 = _entry(_read(root, B, "pdf p. 4"))
    b2 = _entry(_read(root, B, "pdf p. 5"))
    _settle(root, A, a1, _card(
        "Restates the result of page two in plain words with detail.",
        2, claims=[{
            "claim_id": "claim-two", "note_id": "note-demo",
            "logical_direction": "finite variance implies bound",
            "conclusion": "page two claim", "equation_sketch": "P <= V/t^2",
            "objects": ["tail"], "assumptions": ["finite variance"],
            "quantifiers": "all t > 0",
        }],
    ))
    _settle(root, A, a2, _card(
        "Restates the result of page three in plain words with detail.", 3))
    _settle(root, B, b1, _card(
        "Restates the result of page four in plain words with detail.", 4))
    _settle(root, B, b2, _card(
        "Restates the result of page five in plain words with detail.", 5))
    return root


@pytest.fixture
def world(mini_repo: Path) -> Path:
    return _fixture(mini_repo)


def test_batch_full_parity_order_duplicates_and_exact_versions(world: Path):
    root = world
    cards = []
    for _session, pages in ((A, ["pdf p. 2", "pdf p. 3"]), (B, ["pdf p. 4", "pdf p. 5"])):
        for page in pages:
            number = page.split()[-1]
            handle = next(
                path.parent.parent.name[:16] for path in (store_root(root) / "cards").rglob("v1.json")
                if path.parent.name == f"p{number}-{number}"
            )
            cards.append(f"card-{handle}-p{number}-{number}")
    assert len(cards) == 4
    ordered = [cards[2], cards[0], cards[2], cards[1]]
    payload = _ok(_batch(root, A, *ordered, "--json"))
    validate_contract(Path(__file__).resolve().parents[1],
                      "material-cards-read.schema.json", payload)
    assert payload["contract"] == "material-cards-read-v1"
    assert payload["projection"] == "full" and payload["count"] == 4
    assert [row["index"] for row in payload["results"]] == [0, 1, 2, 3]
    assert [row["selector"]["card"] for row in payload["results"]] == ordered
    # Parity with each single-card read for every selector.
    for row in payload["results"]:
        single = _ok(_los(root, "material-card", row["selector"]["card"],
                          "--session", A, "--json"))
        assert row["card"] == single["card"]
    # Duplicate selectors are preserved as distinct positional outputs.
    assert payload["results"][0]["card"] == payload["results"][2]["card"]
    # Exact-version selector resolves that version and never substitutes another.
    exact = _ok(_batch(root, A, "--json", "--selectors",
                       json.dumps([{"card": cards[0], "version": 1}])))
    assert exact["results"][0]["card"]["version"] == 1
    absent = _batch(root, A, "--json", "--selectors",
                    json.dumps([{"card": cards[0], "version": 9}]))
    _refused(absent, "no stored version 9")
    # >16 selectors are refused without partial work.
    too_many = _batch(root, A, "--json", "--selectors",
                      json.dumps([{"card": cards[0]} for _ in range(17)]))
    _refused(too_many, "1-16")
    # Missing/malformed session uses the same refusal site as single read.
    _refused(_los(root, "material-cards", cards[0]), "study session is missing or malformed")
    _refused(_los(root, "material-cards", cards[0], "--session", "bad"), "missing or malformed")


def test_batch_mixed_unknown_refusal_and_compact_projection(world: Path):
    root = world
    digest_name = next((store_root(root) / "cards").rglob("v1.json")).parent.parent.name
    handle = digest_name[:16]
    card_a = f"card-{handle}-p2-2"
    card_b = f"card-{handle}-p3-3"
    unknown = "card-0000000000000000-p1-1"
    before = {
        path.relative_to(store_root(root)).as_posix(): path.read_bytes()
        for path in sorted(store_root(root).rglob("*"))
        if path.is_file() and not path.relative_to(store_root(root)).as_posix().startswith("derived/")
    }
    refused = _batch(root, A, "--json", "--selectors",
                     json.dumps([{"card": card_a}, {"card": unknown}]))
    text = _refused(refused, "selector 1")
    assert unknown in text
    # No partial output and no writes to the private store.
    assert before == {
        path.relative_to(store_root(root)).as_posix(): path.read_bytes()
        for path in sorted(store_root(root).rglob("*"))
        if path.is_file() and not path.relative_to(store_root(root)).as_posix().startswith("derived/")
    }
    compact = _ok(_batch(root, A, "--json", "--projection", "compact",
                         "--selectors", json.dumps([
                             {"card": card_a}, {"card": card_b}])))
    validate_contract(Path(__file__).resolve().parents[1],
                      "material-cards-read.schema.json", compact)
    assert compact["projection"] == "compact"
    for row in compact["results"]:
        card = row["card"]
        assert "paraphrase" not in card
        assert "pointers" not in card
        assert "claims" not in card
        assert card["review"] == "unreviewed" and card["coverage_evidence"] is False
        assert card["record_sha256"].startswith("sha256:")
        assert card["pointers_total"] == 1
        assert card["pointer_pages"] in ([2], [3])
        assert card["settlement_present"] is True
        assert "concept-variance" in card["concepts"]
    serialized = json.dumps(compact)
    assert "Restates the result" not in serialized
    assert "page 2 claim" not in serialized


def test_batch_handle_prefix_ambiguity_refused_until_digest_names_one(world: Path):
    root = world
    # Two stored digests sharing the same 16-hex prefix (test-only synthetic).
    source = next((store_root(root) / "cards").rglob("v1.json"))
    original_digest = source.parent.parent.name
    prefix = "a" * 16
    digests = [prefix + "1" * 48, prefix + "2" * 48]
    for digest in digests:
        target_dir = store_root(root) / "cards" / digest / "p2-2"
        target_dir.mkdir(parents=True, mode=0o700)
        record = json.loads(source.read_text(encoding="utf-8"))
        record["recorded_source_digest"] = digest
        record["card"] = f"card-{prefix}-p2-2"
        record["inspected_range"] = {"start": 2, "end": 2}
        target = target_dir / "v1.json"
        target.write_text(json.dumps(record), encoding="utf-8")
        target.chmod(0o600)
    selector = f"card-{prefix}-p2-2"
    ambiguous = _batch(root, A, "--json", "--selectors",
                       json.dumps([{"card": selector, "version": 1}]))
    _refused(ambiguous, "matches 2 stored digests")
    named = _ok(_batch(root, A, "--json", "--selectors", json.dumps([
        {"card": selector, "version": 1, "file_sha256": "sha256:" + digests[1]}])))
    assert named["results"][0]["card"]["file_sha256"] == "sha256:" + digests[1]
    # Original digest card still readable too.
    _ok(_los(root, "material-card", f"card-{original_digest[:16]}-p2-2", "--session", A))
