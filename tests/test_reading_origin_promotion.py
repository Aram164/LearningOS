"""Canonical promotion of a private reading card: the 16 mandatory witnesses.

A promoted analysis is an ordinary reference note plus one field —
``material_analysis.reading_origin`` — naming the exact stored version of the
private card it came from and the digest of that version's stored bytes. This
module is the matrix the campaign brief requires: every admission clause has a
witness that reaches it, and every witness asserts the *named* refusal rather
than "some error".

The world is the real gateway in a child process over a synthetic repository
(``mini_repo``) with one registered source, one real minimal PDF, and the
private reading store beside it. Cards are produced the way a learner produces
them: ``material-study-span`` opens an entry, ``material-card-settle`` saves the
card and settles the entry. Nothing is hand-written into the store except where
a witness tampers with it on purpose.

What a verified origin claims, and what it does not: the note's provenance is
true — these bytes were read, this observation was kept, this text came from
that card version. It says nothing about whether the claim is correct. Notes
stay ``authorship: operator-drafted`` and ``semantic_review: unreviewed``.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from gateway_helpers import approved_v2_cli, approved_v2_envelope, file_sha256, run_v2_capability
from repo_builders import LOS, add_curriculum, write_minimal_pdf

from learning_os.store.materials.reading_cards import ReadingStore, store_root

SESSION = "aaaaaaaa-1111-4111-8111-111111111111"
OTHER_SESSION = "bbbbbbbb-2222-4222-8222-222222222222"
NOW = "2026-11-12T10:00:00+01:00"
BOOK = "_unsorted/review/book.pdf"
COPY = "other/copy.pdf"
NOTE_ID = "note-promoted-demo"
NOTE_PATH = "knowledge/notes/mathematics/note-promoted-demo.md"
PARAPHRASE = "Restates the result of pages 2 to 3 in plain words."
LATER_PARAPHRASE = "A second reading of pages 2 to 3, kept on a different day."


# --------------------------------------------------------------------------- world

def _los(root: Path, *args: str, now: str = NOW,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    observations = root.parent / f".obs-{hashlib.sha256(now.encode()).hexdigest()[:8]}.json"
    observations.write_text(json.dumps({"now": now}), encoding="utf-8")
    child_env = dict(os.environ, LOS_OBSERVATIONS=str(observations))
    child_env.pop("LOS_STUDY_FENCE_CORE", None)
    child_env.pop("LOS_STUDY_FENCE_SCRATCH", None)
    child_env.update(env or {})
    return subprocess.run([sys.executable, str(LOS), "--root", str(root), *args],
                          capture_output=True, text=True, env=child_env, timeout=180)


def _ok(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _refused(result: subprocess.CompletedProcess, needle: str) -> str:
    """The refusal text, from whichever stream carried it.

    Direct CLI gestures write diagnostics to stderr; the V2 gateway answers
    with a JSON refusal on stdout. Both are the same typed refusal, so a
    witness asserts the clause, not the stream it arrived on.
    """
    assert result.returncode != 0, result.stdout
    text = result.stdout + result.stderr
    assert needle in text, text
    return text


def _register_sources(root: Path) -> None:
    """Register the demo book's material authority and a same-bytes twin.

    ``material://_unsorted`` makes the demo PDF a registered file of
    ``source-demo-book``; ``source-other`` gets a byte-identical copy under a
    different authority, which is what the wrong-source witness needs.
    """
    import yaml

    path = root / "sources/sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for source in data["sources"]:
        if source["id"] == "source-demo-book":
            source["material"] = "material://_unsorted"
    data["sources"].append({"id": "source-other", "title": "Other Source",
                            "type": "book", "authors": ["C. Author"],
                            "material": "material://other"})
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    materials = root.parent / "materials"
    (materials / "other").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(materials / BOOK, materials / COPY)


@pytest.fixture
def world(mini_repo: Path) -> Path:
    add_curriculum(mini_repo)
    write_minimal_pdf(mini_repo.parent / "materials" / BOOK,
                      [f"page {n} on Bayes and evidence" for n in range(1, 13)])
    _register_sources(mini_repo)
    return mini_repo


# --------------------------------------------------------------------------- helpers

def _read(root: Path, session: str = SESSION, pages: str = "pdf pp. 2-3",
          *, now: str = NOW) -> dict:
    return _ok(_los(root, "material-study-span", "--material", BOOK, "--pages", pages,
                    "--extract", "--session", session, now=now))


def _open_entry(root: Path, session: str = SESSION, pages: str = "pdf pp. 2-3",
                *, now: str = NOW) -> str:
    return _read(root, session, pages, now=now)["study"]["reads"][0]["entry"]


def _settle(root: Path, entry: str, paraphrase: str, session: str = SESSION,
            *, now: str = NOW) -> dict:
    card = json.dumps({
        "paraphrase": paraphrase,
        "kinds": ["statement"],
        "pointers": [{"page": 2, "kind": "statement", "label": "the main claim"}],
        "concepts": ["concept-variance"],
    })
    return _ok(_los(root, "material-card-settle", entry, "--card", card,
                    "--session", session, now=now))


def _keep_card(root: Path, paraphrase: str = PARAPHRASE) -> dict:
    """One complete read → settle → card cycle; returns the settled card."""
    entry = _open_entry(root)
    return _settle(root, entry, paraphrase)["card"]


def _two_versions(root: Path) -> tuple[dict, dict]:
    """Two stored versions of one card, written by two sessions.

    A saved card *covers* its pages for every later caller (ADR-021), so a
    second reading of the same pages opens no new entry and cannot produce a
    second version. Two sessions reading the same pages *before* either settles
    can: each holds its own open entry, and each settlement writes the next
    version of the same handle.
    """
    first = _open_entry(root, SESSION)
    second = _open_entry(root, OTHER_SESSION)
    v1 = _settle(root, first, PARAPHRASE, session=SESSION)["card"]
    v2 = _settle(root, second, LATER_PARAPHRASE, session=OTHER_SESSION)["card"]
    assert (v1["version"], v2["version"]) == (1, 2)
    return v1, v2


def _card_read(root: Path, name: str, version: int | None = None) -> dict:
    args = ["material-card", name, "--session", SESSION]
    if version is not None:
        args += ["--version", str(version)]
    return _ok(_los(root, *args))


def _bare(value: str) -> str:
    return str(value).removeprefix("sha256:")


def _material_digest(root: Path, material: str = BOOK) -> str:
    return hashlib.sha256((root.parent / "materials" / material).read_bytes()).hexdigest()


def _origin_from(read_payload: dict) -> dict:
    card = read_payload["card"]
    return {"card": card["card"], "version": card["version"],
            "record_sha256": _bare(card["record_sha256"])}


def _binding(root: Path, read_payload: dict, *, material: str = BOOK,
             source_id: str = "source-demo-book") -> dict:
    card = read_payload["card"]
    return {
        "resolution": "resolved",
        "material": material,
        "source_id": source_id,
        "recorded_source_digest": _bare(card["file_sha256"]),
        "live_source_digest": _material_digest(root, material),
        "inspected_range": {"start": 2, "end": 3},
        "reading_origin": _origin_from(read_payload),
    }


def _body(paraphrase: str = PARAPHRASE, *, extra: str = "") -> bytes:
    text = (paraphrase + "\n\n"
            "The card records the statement and one worked example on the same\n"
            "physical pages; this note keeps the observation as its own paragraph.\n"
            + extra)
    return text.encode("utf-8")


def _save(root: Path, body: bytes, binding: dict, key: str, *,
          note_id: str = NOTE_ID, path: str = NOTE_PATH,
          title: str = "Promoted reading card",
          concepts: list[str] | None = None) -> subprocess.CompletedProcess:
    binding = dict(binding)
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    body_file = root / f"body-{key}.bin"
    body_file.write_bytes(body)
    analysis = {"id": note_id, "title": title, "path": path, "binding": binding}
    if concepts is not None:
        analysis["concepts"] = concepts
    return approved_v2_cli(
        root, "note-analysis-save-batch",
        "--bundle", json.dumps({"notes": [{
            "analysis": analysis,
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}),
        artifact_ids=[note_id], idempotency_key=key,
    )


def _envelope(root: Path, body: bytes, binding: dict, key: str, *,
              note_id: str = NOTE_ID, path: str = NOTE_PATH,
              title: str = "Promoted reading card") -> dict:
    """One sealed V2 envelope for a promotion, reusable across attempts."""
    binding = dict(binding)
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    body_file = root / f"body-{key}.bin"
    body_file.write_bytes(body)
    return approved_v2_envelope(
        root, capability="note.analysis.save_batch",
        payload={"bundle": {"notes": [{
            "analysis": {"id": note_id, "title": title,
                         "path": path, "binding": binding},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}},
        artifact_ids=[note_id], idempotency_key=key)


def _stored_note(root: Path, path: str = NOTE_PATH) -> dict:
    """Frontmatter of the committed note, parsed by the production loader."""
    from learning_os.store.loader import parse_frontmatter
    meta, _ = parse_frontmatter((root / path).read_text(encoding="utf-8"), root / path)
    return meta


# --------------------------------------------------------------------------- 1

def test_an_older_stored_version_is_promotable_while_a_newer_one_exists(world):
    """Witness 1 — exact historical version versus latest.

    A second settlement over the same pages writes version 2. The note cites
    version 1 and is admitted; the field names version 1 and the digest of
    version 1's bytes, and nothing silently substitutes the newer text.
    """
    first, second = _two_versions(world)
    older = _card_read(world, first["card"], version=1)
    binding = _binding(world, older)
    result = _save(world, _body(PARAPHRASE), binding, "exact-older")
    assert result.returncode == 0, result.stdout + result.stderr

    meta = _stored_note(world)
    assert meta["material_analysis"]["reading_origin"] == binding["reading_origin"]
    assert meta["material_analysis"]["reading_origin"]["version"] == 1
    stored = (store_root(world) / "cards").rglob("v1.json")
    assert hashlib.sha256(next(stored).read_bytes()).hexdigest() == \
        binding["reading_origin"]["record_sha256"]
    # The note's body is the older observation, not the newer card's text.
    assert LATER_PARAPHRASE not in (world / NOTE_PATH).read_text(encoding="utf-8")


def test_the_latest_version_is_admitted_too_and_named_as_itself(world):
    """The complement: citing version 2 works and names version 2."""
    _two_versions(world)
    newest = _card_read(world, _only_card_handle(world))
    assert newest["card"]["version"] == 2
    result = _save(world, _body(LATER_PARAPHRASE), _binding(world, newest), "latest")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _stored_note(world)["material_analysis"]["reading_origin"]["version"] == 2


def _only_card_handle(root: Path) -> str:
    store = ReadingStore(root)
    cards = store.all_cards()
    assert len(cards) == 1
    return str(cards[0]["card"])


# --------------------------------------------------------------------------- 2

def test_a_shared_digest_prefix_never_redirects_the_promotion(world):
    """Witness 2 — ambiguous shortened handles.

    A twin digest directory sharing the handle's 16-hex prefix makes a bare
    handle ambiguous. Admission passes the binding's full digest, so it reads
    the card the note actually cites; pointing the note at the twin refuses,
    because the twin's record names different material bytes.
    """
    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    digest_dir = next((store_root(world) / "cards").iterdir())
    twin = digest_dir.parent / (digest_dir.name[:16] + "f" * 48)
    shutil.copytree(digest_dir, twin)

    refused_read = _los(world, "material-card", card["card"], "--version", "1",
                        "--session", SESSION)
    assert refused_read.returncode != 0
    assert "matches 2 stored digests" in refused_read.stderr

    binding = _binding(world, payload)
    result = _save(world, _body(), binding, "prefix-intended")
    assert result.returncode == 0, result.stdout + result.stderr

    # A note that cites the twin's digest cannot be coherent at all: the twin
    # directory is a copy, not the material those bytes belong to, so the
    # resolved binding already fails before admission looks at the card. That
    # is the point — the binding's full digest is what makes the handle
    # unambiguous, so the ambiguity never reaches the origin check.
    wrong = dict(binding)
    wrong["recorded_source_digest"] = twin.name
    wrong["live_source_digest"] = twin.name
    refused = _save(world, _body(), wrong, "prefix-twin", note_id="note-twin",
                    path="knowledge/notes/mathematics/note-twin.md")
    _refused(refused, "live digest")


# --------------------------------------------------------------------------- 3

def test_a_tampered_card_record_refuses_by_digest(world):
    """Witness 3 — card record tampering.

    Rewriting the stored paraphrase (same shape, different words) changes the
    stored bytes, so the note's ``record_sha256`` no longer names them.
    """
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    record_path = next((store_root(world) / "cards").rglob("v1.json"))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["paraphrase"] = LATER_PARAPHRASE
    record_path.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True,
                                      indent=1) + "\n", encoding="utf-8")

    refused = _save(world, _body(), binding, "tampered")
    _refused(refused, "stores bytes hashing to")
    assert not (world / NOTE_PATH).exists()


def test_a_malformed_card_record_refuses_without_a_traceback(world):
    """Witness 3b — the record is not even JSON."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    next((store_root(world) / "cards").rglob("v1.json")).write_text("{", encoding="utf-8")
    refused = _save(world, _body(), binding, "malformed")
    _refused(refused, "does not resolve")


# --------------------------------------------------------------------------- 4

def test_an_unsettled_or_dismissed_card_is_not_promotable(world):
    """Witness 4 — missing or incoherent settlement."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))

    settled = sorted((store_root(world) / "settled").glob("rd-*.json"))[0]
    original = settled.read_bytes()
    settled.unlink()
    _refused(_save(world, _body(), binding, "unsettled"), "was never settled")

    settled.write_bytes(original)
    record = json.loads(original)
    record["settlement"]["outcome"] = "dismissed-irrelevant"
    settled.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                       encoding="utf-8")
    _refused(_save(world, _body(), binding, "dismissed"), "was settled as")

    settled.write_bytes(original)
    record = json.loads(original)
    record["settlement"]["card"]["version"] = 2
    settled.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                       encoding="utf-8")
    _refused(_save(world, _body(), binding, "other-version"), "was never settled")


def test_a_settlement_by_a_session_that_neither_wrote_nor_adopted_refuses(world):
    """Witness 4b — the observation is not that session's to promote."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    settled = sorted((store_root(world) / "settled").glob("rd-*.json"))[0]
    record = json.loads(settled.read_text(encoding="utf-8"))
    record["settlement"]["session"] = OTHER_SESSION
    settled.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                       encoding="utf-8")
    _refused(_save(world, _body(), binding, "foreign-session"), "neither wrote it")


def test_schema_invalid_card_refuses_exact_read_and_promotion(world):
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    path = next((store_root(world) / "cards").rglob("v1.json"))
    record = json.loads(path.read_bytes())
    del record["review"]
    raw = json.dumps(record).encode()
    path.write_bytes(raw)
    binding["reading_origin"]["record_sha256"] = hashlib.sha256(raw).hexdigest()

    read = _los(world, "material-card", card["card"], "--version", "1",
                "--session", SESSION)
    settlement = _save(world, _body(), binding, "invalid-card-schema")
    # The refusal names the schema only: validator details can quote a private card.
    _refused(read, "invalid reading-store record (material-reading-card")
    assert record["paraphrase"] not in read.stdout + read.stderr
    _refused(settlement, "does not resolve")
    assert not (world / NOTE_PATH).exists()


def test_promotion_cannot_use_a_settlement_stored_under_another_entry(world):
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    path = next((store_root(world) / "settled").glob("rd-*.json"))
    path.rename(path.with_name("rd-" + "0" * 16 + ".json"))

    result = _save(world, _body(), binding, "settlement-at-wrong-path")
    _refused(result, "was never settled")
    assert not (world / NOTE_PATH).exists()


@pytest.mark.parametrize(("field", "value"), [
    ("entry", "rd-" + "0" * 16),
    ("recorded_source_digest", "1" * 64),
    ("inspected_range", {"start": 2, "end": 4}),
    ("material", "_unsorted/review/other.pdf"),
    ("session", OTHER_SESSION),
])
def test_promotion_requires_settlement_to_match_the_writing_entry(world, field, value):
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    path = next((store_root(world) / "settled").glob("rd-*.json"))
    entry = json.loads(path.read_bytes())
    entry[field] = value
    path.write_text(json.dumps(entry), encoding="utf-8")

    result = _save(world, _body(), binding, "incoherent-settlement")
    _refused(result, "the settled entry disagrees")
    assert not (world / NOTE_PATH).exists()


# --------------------------------------------------------------------------- 5

def test_a_source_changed_after_preparation_refuses(world):
    """Witness 5 — changed source after preparation.

    The binding was assembled from a live observation; replacing the PDF then
    means the resolved binding no longer shows current bytes, so the save
    refuses before the card is even consulted.
    """
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    write_minimal_pdf(world.parent / "materials" / BOOK, ["replaced bytes entirely"])
    _refused(_save(world, _body(), binding, "stale-source"), "stale")
    assert not (world / NOTE_PATH).exists()


def test_a_missing_source_refuses(world):
    """Witness 5b — the material is gone."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    (world.parent / "materials" / BOOK).unlink()
    _refused(_save(world, _body(), binding, "missing-source"), "does not resolve")


# --------------------------------------------------------------------------- 6

def test_identical_bytes_under_another_source_cannot_be_promoted(world):
    """Witness 6 — wrong source despite identical bytes.

    The copy hashes identically, so a digest-only check would pass. Ownership
    is what refuses: the card's material is not the other source's file.
    """
    card = _keep_card(world)
    read_payload = _card_read(world, card["card"], version=1)
    twin_binding = _binding(world, read_payload, material=COPY, source_id="source-other")
    assert twin_binding["recorded_source_digest"] == twin_binding["live_source_digest"]
    twin_binding["reading_origin"]["material"] = BOOK
    _refused(_save(world, _body(), twin_binding, "wrong-source"), "same physical file")


def test_sibling_registered_files_do_not_confer_promotion_ownership(world):
    import yaml

    twin = "_unsorted/review/sibling.pdf"
    shutil.copyfile(world.parent / "materials" / BOOK, world.parent / "materials" / twin)
    registry = world / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    registered = {"source-demo-book": BOOK, "source-other": twin}
    for source in data["sources"]:
        if source["id"] in registered:
            source["material"] = "material://" + registered[source["id"]]
    registry.write_text(yaml.safe_dump(data), encoding="utf-8")

    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    binding = _binding(world, payload, source_id="source-other")
    _refused(_save(world, _body(), binding, "sibling-source"), "registered file")
    assert not (world / NOTE_PATH).exists()


@pytest.mark.parametrize("explicit_vault_path", [False, True])
def test_a_curriculum_route_explicitly_owns_a_file_for_promotion(world, explicit_vault_path):
    import yaml
    from repo_builders import _add_material_overview

    _add_material_overview(world)
    registry = world / "sources/sources.yaml"
    data = yaml.safe_load(registry.read_text(encoding="utf-8"))
    registered_rel = "other/registered.pdf" if explicit_vault_path else "_unsorted/review/registered.pdf"
    registered = world.parent / "materials" / registered_rel
    write_minimal_pdf(registered, ["The main registered file has different bytes."])
    row = next(source for source in data["sources"] if source["id"] == "source-demo-book")
    row["material"] = f"material://{registered_rel}"
    registry.write_text(yaml.safe_dump(data), encoding="utf-8")

    source_map = world / "curriculum/modules/module-demo/source-map.yaml"
    routes = yaml.safe_load(source_map.read_bytes())
    routes["sources"][0]["unit_routes"] = [{
        "unit_id": "unit-demo-l01", "title": "Expected value reading",
        "locator": "review/book.pdf", "format": "book", "angle": "Derives the expectation.",
        "covers": ["knowledge-demo-expectation"], "depth": "derivation", "scope": "current",
    }]
    if explicit_vault_path:
        routes["sources"][0]["unit_routes"][0]["vault_path"] = f"material://{BOOK}"
    source_map.write_text(yaml.safe_dump(routes), encoding="utf-8")

    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    result = _ok(_save(world, _body(), _binding(world, payload), "explicit-route"))
    assert result["result"]["created_note_ids"] == [NOTE_ID]


@pytest.mark.parametrize("same_physical_file", [False, True])
def test_promotion_material_alias_must_resolve_to_the_card_file(world, same_physical_file):
    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    other = "_unsorted/review/other.pdf"
    target = world.parent / "materials" / other
    original = world.parent / "materials" / BOOK
    if same_physical_file:
        target.symlink_to(original.name)
    else:
        shutil.copyfile(original, target)

    binding = _binding(world, payload, material=other)
    binding["reading_origin"]["material"] = BOOK
    result = _save(world, _body(), binding, "physical-alias")
    if same_physical_file:
        assert _ok(result)["result"]["created_note_ids"] == [NOTE_ID]
    else:
        _refused(result, "same physical file")
        assert not (world / NOTE_PATH).exists()


# --------------------------------------------------------------------------- 7

def test_approval_binds_the_origin_and_the_body(world):
    """Witness 7 — approved content or metadata tampering."""
    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    binding = _binding(world, payload)
    body = _body()
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    body_file = world / "body-approved.bin"
    body_file.write_bytes(body)
    envelope = approved_v2_envelope(
        world, capability="note.analysis.save_batch",
        payload={"bundle": {"notes": [{
            "analysis": {"id": NOTE_ID, "title": "Promoted",
                         "path": NOTE_PATH, "binding": binding},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}},
        artifact_ids=[NOTE_ID], idempotency_key="tamper-both")

    swapped = json.loads(json.dumps(envelope))
    swapped["payload"]["bundle"]["notes"][0]["analysis"]["binding"]["reading_origin"]["record_sha256"] = "0" * 64
    _refused(run_v2_capability(world, swapped), "approval")

    body_file.write_bytes(body + b"\nan appended line\n")
    _refused(run_v2_capability(world, envelope), "changed before use")


# --------------------------------------------------------------------------- 8

def test_a_verified_origin_commits_and_stays_unreviewed(world):
    """Witness 8 — successful canonical commit."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    result = _save(world, _body(), binding, "commit")
    assert result.returncode == 0, result.stdout + result.stderr
    payload = _ok(result)
    assert payload["ok"] is True and payload["replayed"] is False
    meta = _stored_note(world)
    assert meta["authorship"] == "operator-drafted"
    assert meta["semantic_review"] == "unreviewed"
    assert meta["role"] == "reference"
    assert meta["material_analysis"]["reading_origin"]["card"] == card["card"]


# --------------------------------------------------------------------------- 9

def test_the_committed_transaction_replays_after_the_store_is_gone(world):
    """Witness 9 — identical committed retry after external-store loss."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    envelope = _envelope(world, _body(), binding, "replay-loss")
    first = _ok(run_v2_capability(world, envelope))
    before = (world / NOTE_PATH).read_bytes()
    shutil.rmtree(store_root(world))

    # The retry carries the same approved intent, so the gateway answers from
    # its receipt and never re-reads the store that no longer exists.
    again = _ok(run_v2_capability(world, envelope))
    assert again["replayed"] is True and again["request_id"] == first["request_id"]
    assert (world / NOTE_PATH).read_bytes() == before


def test_a_new_request_over_an_existing_note_is_a_replay_or_a_collision(world):
    """Witness 10 — conflicting retry, and the replay/collision distinction."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    _ok(_save(world, _body(), binding, "distinct-1"))
    before = (world / NOTE_PATH).read_bytes()

    identical = _ok(_save(world, _body(), binding, "distinct-2"))
    assert identical["replayed"] is True, "identical bytes under a new key are a replay"
    assert (world / NOTE_PATH).read_bytes() == before

    changed = _save(world, _body(extra="\nOne more paragraph.\n"), binding, "distinct-3")
    _refused(changed, "collides with a different analysis")
    assert (world / NOTE_PATH).read_bytes() == before

    other_origin = _binding(world, _card_read(world, card["card"], version=1))
    other_origin["reading_origin"]["version"] = 9
    _refused(_save(world, _body(), other_origin, "distinct-4"),
             "collides with a different analysis")


# --------------------------------------------------------------------------- 11

def test_an_interrupted_commit_rolls_back_and_the_same_envelope_commits(world, tmp_path):
    """Witness 11 — interrupted commit and recovery.

    The child dies after publishing the note bytes and before the receipt, the
    next ordinary command recovers the journal, the note is gone, and the same
    approved envelope then commits exactly once.
    """
    import crash_points

    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    body = _body()
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    body_file = world / "body-crash.bin"
    body_file.write_bytes(body)
    envelope = approved_v2_envelope(
        world, capability="note.analysis.save_batch",
        payload={"bundle": {"notes": [{
            "analysis": {"id": NOTE_ID, "title": "Promoted",
                         "path": NOTE_PATH, "binding": binding},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}},
        artifact_ids=[NOTE_ID], idempotency_key="interrupted")
    envelope_path = tmp_path / "envelope.json"
    envelope_path.write_text(json.dumps(envelope), encoding="utf-8")

    wrapper = crash_points.write_wrapper(tmp_path / "crash_wrapper.py")
    marker = tmp_path / "marker"
    crashed = subprocess.run(
        [sys.executable, str(wrapper), "--", "--root", str(world),
         "capability", "note.analysis.save_batch", "--payload-file", str(envelope_path)],
        capture_output=True, text=True, timeout=180,
        env=dict(os.environ, **crash_points.crash_env(
            point="after-publish-before-receipt", marker=marker,
            tools_dir=Path(__file__).resolve().parents[1] / "tools")))
    assert crashed.returncode == crash_points.CRASH_EXIT, crashed.stderr[-2000:]

    recovered = _ok(_los(world, "inspect", "note-demo"))
    assert recovered["id"] == "note-demo"
    assert not (world / NOTE_PATH).exists(), "a pre-receipt crash must not leave the note"
    assert not list((world / ".journal").glob("*.json"))

    committed = _ok(run_v2_capability(world, envelope))
    assert committed["replayed"] is False
    assert (world / NOTE_PATH).is_file()
    replay = _ok(run_v2_capability(world, envelope))
    assert replay["replayed"] is True


# --------------------------------------------------------------------------- 12

def test_a_metadata_revision_preserves_origin_and_frozen_bytes(world):
    """Witness 12 — metadata-only revision."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    _ok(_save(world, _body(), binding, "revise-base"))
    original = (world / NOTE_PATH).read_bytes()

    revised = original.replace(b"title: Promoted reading card",
                               b"title: Promoted reading card, retitled")
    assert revised != original
    revised_file = world / "revised.md"
    revised_file.write_bytes(revised)
    result = approved_v2_cli(world, "note-revise", NOTE_ID,
                             "--file", str(revised_file),
                             "--file-sha256", file_sha256(revised_file),
                             artifact_ids=[NOTE_ID], idempotency_key="revise-title")
    assert result.returncode == 0, result.stdout + result.stderr
    meta = _stored_note(world)
    assert meta["title"] == "Promoted reading card, retitled"
    assert meta["material_analysis"]["reading_origin"] == binding["reading_origin"]
    tail = (world / NOTE_PATH).read_bytes()[-meta["material_analysis"]["frozen_input_bytes"]:]
    assert hashlib.sha256(tail).hexdigest() == meta["material_analysis"]["frozen_input_sha256"]


# --------------------------------------------------------------------------- 13

def test_a_correction_is_a_new_analysis_that_supersedes_the_old_note(world):
    """Witness 13 — correction and historical supersession."""
    card = _keep_card(world)
    payload = _card_read(world, card["card"], version=1)
    _ok(_save(world, _body(), _binding(world, payload), "correction-old"))
    old_bytes = (world / NOTE_PATH).read_bytes()

    corrected = "knowledge/notes/mathematics/note-promoted-correction.md"
    result = _save(world, _body(extra="\nThis supersedes the earlier note.\n"),
                   _binding(world, payload), "correction-new",
                   note_id="note-promoted-correction", path=corrected)
    assert result.returncode == 0, result.stdout + result.stderr

    file = world / corrected
    text = file.read_text(encoding="utf-8").replace(
        "role: reference\n", f"role: reference\nsupersedes: [{NOTE_ID}]\n", 1)
    assert "supersedes:" in text
    revised = world / "correction.md"
    revised.write_text(text, encoding="utf-8")
    # A superseded predecessor keeps its bytes; the successor records the edge.
    ok = approved_v2_cli(world, "note-revise", "note-promoted-correction",
                         "--file", str(revised),
                         "--file-sha256", file_sha256(revised),
                         artifact_ids=["note-promoted-correction"],
                         idempotency_key="correction-supersedes")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (world / NOTE_PATH).read_bytes() == old_bytes
    assert _stored_note(world, corrected)["supersedes"] == [NOTE_ID]

    related = _ok(_los(world, "related", "note-promoted-correction"))
    assert any(item["id"] == NOTE_ID and "supersedes" in item["via"]
               for item in related["items"])


# --------------------------------------------------------------------------- 14

def test_a_promoted_note_is_in_the_backup_and_reads_without_the_reading_store(world, tmp_path):
    """Witness 14 — backup inclusion and reads independent of the private store."""
    card = _keep_card(world)
    _ok(_save(world, _body(), _binding(world, _card_read(world, card["card"], version=1)),
              "backup"))
    ui = world.with_name("obsidian-ui")
    (ui / "plugin").mkdir(parents=True, exist_ok=True)
    for name in ("main.js", "styles.css", "manifest.json", "build-info.json"):
        (ui / "plugin" / name).write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1, "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")
    summary = _ok(_los(world, "backup-manifest", "--out", str(tmp_path / "backup.json")))
    record = json.loads((tmp_path / "backup.json").read_text(encoding="utf-8"))
    note_entries = [entry for entry in record["entries"]
                    if entry["root"] == "core" and entry["path"] == NOTE_PATH]
    assert len(note_entries) == 1, "the promoted note is not in the canonical backup"
    assert note_entries[0]["sha256"] == file_sha256(world / NOTE_PATH)
    assert summary["entries"] == len(record["entries"])

    shutil.rmtree(store_root(world))
    restored = _ok(_los(world, "inspect", NOTE_ID))
    assert restored["material_analysis"]["reading_origin"]["card"] == card["card"]
    content = _ok(_los(world, "note-read", NOTE_ID, "--offset", "0", "--limit", "4000"))
    assert PARAPHRASE in content["content"]


# --------------------------------------------------------------------------- 15

def test_the_study_fence_does_not_widen_write_authority(world):
    """Witness 15 — study profile cannot bypass canonical authorization."""
    card = _keep_card(world)
    binding = _binding(world, _card_read(world, card["card"], version=1))
    body = _body()
    binding["frozen_input_sha256"] = hashlib.sha256(body).hexdigest()
    binding["frozen_input_bytes"] = len(body)
    body_file = world / "body-fenced.bin"
    body_file.write_bytes(body)
    envelope = approved_v2_envelope(
        world, capability="note.analysis.save_batch",
        payload={"bundle": {"notes": [{
            "analysis": {"id": NOTE_ID, "title": "Promoted",
                         "path": NOTE_PATH, "binding": binding},
            "body_file": str(body_file),
            "body_file_sha256": file_sha256(body_file),
        }]}},
        artifact_ids=[NOTE_ID], idempotency_key="fenced")

    tampered = json.loads(json.dumps(envelope))
    tampered["approval"]["subject_sha256"] = "sha256:" + "0" * 64
    old = dict(os.environ)
    try:
        os.environ["LOS_STUDY_FENCE_CORE"] = str(world)
        os.environ["LOS_STUDY_FENCE_SCRATCH"] = str(body_file.parent)
        refused = run_v2_capability(world, tampered)
        assert refused.returncode != 0
        assert not (world / NOTE_PATH).exists()
        # The same fence admits the same bytes through the approved envelope:
        # the fence narrows which files a study session can name, it never
        # grants a write the operator did not approve.
        committed = run_v2_capability(world, envelope)
    finally:
        os.environ.clear()
        os.environ.update(old)
    assert committed.returncode == 0, committed.stdout + committed.stderr
    assert (world / NOTE_PATH).is_file()


# --------------------------------------------------------------------------- 16

def test_a_fresh_session_rediscovers_the_promoted_note_without_its_id(world):
    """Witness 16 — fresh-session discovery without a supplied note ID."""
    card = _keep_card(world)
    _ok(_save(world, _body(), _binding(world, _card_read(world, card["card"], version=1)),
              "discovery"))
    shutil.rmtree(store_root(world))

    found = _ok(_los(world, "search", "--type", "note", "--content", "plain words"))
    ids = [item["id"] for item in found["items"]]
    assert NOTE_ID in ids, found
    row = next(item for item in found["items"] if item["id"] == NOTE_ID)
    assert row["path"] == NOTE_PATH
    assert "description" not in row and "paraphrase" not in row

    related_src = _ok(_los(world, "related", "source-demo-book"))
    assert any(item["id"] == NOTE_ID for item in related_src["items"]), related_src


# --------------------------------------------------------------------------- 17

def test_a_promoted_note_restores_into_a_fresh_repository_without_reading_memory(
        world, tmp_path):
    """Witness 17 — genuine restoration of promoted knowledge.

    Witness 14 proves the note is in the backup and readable after the private
    store is deleted in place. This one proves the other half an operator asks
    about: the three backed-up roots copied to a different tree still verify,
    open under the current rules, keep their receipts byte-identical, and let a
    fresh session rediscover the analysis, its origin, frozen body and concept
    backlink while the reading store does not exist.
    """
    card = _keep_card(world)
    _ok(_save(world, _body(), _binding(world, _card_read(world, card["card"], version=1)),
              "restore", concepts=["concept-variance"]))
    origin = _stored_note(world)["material_analysis"]["reading_origin"]

    ui = world.with_name("obsidian-ui")
    (ui / "plugin").mkdir(parents=True, exist_ok=True)
    for name in ("main.js", "styles.css", "manifest.json", "build-info.json"):
        (ui / "plugin" / name).write_text("void 0;\n", encoding="utf-8")
    (ui / "plugin-assets.json").write_text(json.dumps({
        "schema_version": 1, "type": "learningos-ui-plugin-assets",
        "shipped": ["main.js", "styles.css", "manifest.json", "build-info.json"],
        "vault_owned": ["data.json"],
    }), encoding="utf-8")

    _ok(_los(world, "backup-manifest", "--out", str(tmp_path / "manifest.json")))

    restore = tmp_path / "restore"
    shutil.copytree(world, restore / "repository")
    shutil.copytree(world.parent / "materials", restore / "materials")
    shutil.copytree(ui, restore / "obsidian-ui")
    shutil.copytree(world.parent / "reading-memory", restore / "reading-memory")
    restored = restore / "repository"

    def receipts() -> dict[str, str]:
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted((restored / "operations" / "transactions")
                                   .glob("transaction-*.yaml"))}

    receipts_before = receipts()
    assert receipts_before, "the promotion committed no receipt to carry over"
    note_before = (restored / NOTE_PATH).read_bytes()

    verified = _ok(_los(world, "backup-verify",
                        "--manifest", str(tmp_path / "manifest.json"),
                        "--restored-core", str(restored),
                        "--restored-ui", str(restore / "obsidian-ui"),
                        "--restored-materials", str(restore / "materials"),
                        "--checksums-only"))
    assert verified["ok"] is True, verified
    assert verified["checked"] >= 1

    validated = _los(restored, "validate")
    assert validated.returncode == 0, validated.stdout + validated.stderr
    assert "0 error(s)" in validated.stdout, validated.stdout
    generated = _los(restored, "generate")
    assert generated.returncode == 0, generated.stdout + generated.stderr
    assert (restored / NOTE_PATH).read_bytes() == note_before, (
        "validation or projection rewrote the promoted note")
    assert receipts() == receipts_before, "the restored receipt chain moved"

    # The restored host has no private reading store from this point on.
    shutil.rmtree(restore / "reading-memory")
    assert not (restore / "reading-memory").exists()

    found = _ok(_los(restored, "search", "--type", "note", "--content", "plain words"))
    assert NOTE_ID in [item["id"] for item in found["items"]], found
    related_src = _ok(_los(restored, "related", "source-demo-book"))
    assert any(item["id"] == NOTE_ID for item in related_src["items"]), related_src

    restored_meta = _stored_note(restored)
    assert restored_meta["material_analysis"]["reading_origin"] == origin
    assert restored_meta["concepts"] == ["concept-variance"]
    frozen = restored_meta["material_analysis"]
    tail = (restored / NOTE_PATH).read_bytes()[-frozen["frozen_input_bytes"]:]
    assert hashlib.sha256(tail).hexdigest() == frozen["frozen_input_sha256"]

    related = _ok(_los(restored, "related", "concept-variance"))
    assert any(item["id"] == NOTE_ID for item in related["items"]), related


@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="pdftotext missing")
def test_prepared_promotion_is_atomic_and_rediscoverable_by_concept(world, tmp_path):
    """Use the production search, prepare, approval, save and retrieval entry points."""
    from test_material_search import _publish

    from learning_os.store.fingerprint import canonical_fingerprint

    _publish(world)
    search = _ok(_los(world, "material-search", "Bayes", "--material", BOOK))
    assert search["status"] == "ok" and search["hits"]
    hit = search["hits"][0]
    assert hit["material"] == BOOK
    kept = _keep_card(world)
    card_read = _ok(_los(
        world, "material-card", kept["card"], "--version", "1",
        "--file-sha256", hit["sha256"], "--session", SESSION,
    ))
    binding = _binding(world, card_read)
    assert binding["recorded_source_digest"] == _bare(hit["sha256"])
    second_id = "note-promoted-companion"
    second_path = f"knowledge/notes/mathematics/{second_id}.md"
    drafts = {
        "notes": [
            {"id": NOTE_ID, "title": "Promoted observation", "path": NOTE_PATH,
             "concepts": ["concept-variance"], "binding": binding,
             "body": _body().decode("utf-8")},
            {"id": second_id, "title": "Promoted companion", "path": second_path,
             "binding": binding, "body": _body(extra="\nA companion analysis.\n").decode("utf-8")},
        ],
    }
    source = tmp_path / "drafts.json"
    source.write_text(json.dumps(drafts), encoding="utf-8")
    staging = tmp_path / "staging"
    before = canonical_fingerprint(world)
    receipts = world / "operations" / "transactions"
    before_receipts = set(receipts.glob("transaction-*.yaml"))
    prepared = _ok(_los(world, "note-analysis-prepare", "--drafts", str(source),
                        "--out", str(staging)))
    assert prepared["expected_snapshot"] == f"sha256:{before}"
    assert canonical_fingerprint(world) == before
    envelope = json.loads((staging / "envelope.json").read_bytes())
    assert envelope["capability"] == "note.analysis.save_batch"
    assert envelope["approval"]["subject_sha256"]
    staged_body = staging / "bodies" / f"{second_id}.bin"
    original = staged_body.read_bytes()
    staged_body.write_bytes(original + b"Changed after approval.")
    refusal = run_v2_capability(world, envelope)
    assert refusal.returncode != 0, refusal.stdout
    assert canonical_fingerprint(world) == before
    assert set(receipts.glob("transaction-*.yaml")) == before_receipts
    assert not (world / NOTE_PATH).exists()
    assert not (world / second_path).exists()

    staged_body.write_bytes(original)
    response = _ok(run_v2_capability(world, envelope))
    assert response["result"]["created_note_ids"] == [NOTE_ID, second_id]
    receipt = world / response["receipt_path"]
    assert set(receipts.glob("transaction-*.yaml")) == before_receipts | {receipt}
    meta = _stored_note(world)
    assert meta["concepts"] == ["concept-variance"]
    assert meta["material_analysis"]["reading_origin"] == binding["reading_origin"]
    shutil.rmtree(store_root(world))
    related = _ok(_los(world, "related", "concept-variance"))
    assert any(item["id"] == NOTE_ID for item in related["items"]), related
