"""Witness separate scoped reads and deterministic context budgeting."""

import hashlib
import json
import shlex
import shutil
from pathlib import Path

import build_material_search_index as builder
import build_material_semantic_index as semantic_builder
import material_text
import pytest
import yaml
from test_research_memory import (
    BOOK,
    MLE_PDF,
    NOW,
    OTHER_BOOK,
    SRC,
    WS_DELEGATED,
    WS_OTHER,
    _los,
    _ok,
    _quote_item,
    _setup_world,
)

from learning_os.app.context import OpContext
from learning_os.app.handlers.research_context import research_context
from learning_os.domain.failures import WriteRefused
from learning_os.store.contracts.gateway import research_broker_context
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.materials import search_index
from learning_os.store.materials.research_store import ResearchStore
from learning_os.store.materials.semantic_index import HashEmbedder, text_cache_dir
from learning_os.store.private_journal import canonical_json_bytes

ROOT = Path(__file__).resolve().parents[1]
QUERY = "expected value"
CONCEPT = "concept-expected-value"


@pytest.fixture
def world(mini_repo: Path) -> Path:
    return _setup_world(mini_repo)


@pytest.fixture
def indexed_world(world: Path) -> Path:
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    assert material_text.main([
        "--cache-dir", str(world / "generated/.text-cache"),
        "--manifest", str(world / "records/materials-manifest.yaml"),
        "--materials-root", str(world.parent / "materials"),
    ]) == 0
    builder.build_index_generation(world)
    return world


def _read(world: Path, *flags: str) -> dict:
    answer = _ok(_los(world, "research-context", QUERY, *flags, "--json"))
    validate_contract(ROOT, "research-context.schema.json", answer)
    return answer


def test_context_default_and_explicit_lexical_are_byte_identical(indexed_world):
    default = _los(indexed_world, "research-context", QUERY, "--json")
    lexical = _los(indexed_world, "research-context", QUERY, "--mode", "lexical", "--json")
    answer = _ok(default)
    assert _ok(lexical) == answer
    assert lexical.stdout == default.stdout
    validate_contract(ROOT, "research-context.schema.json", answer)
    bucket = answer["primary_material_passages"]
    assert bucket["retrieval_mode"] == "lexical"
    assert "semantic" not in bucket and "requested_mode" not in bucket


def test_context_uses_one_registry_walk_and_keeps_exact_and_folder_owners(indexed_world, monkeypatch):
    sources_path = indexed_world / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    sources["sources"].append({
        **sources["sources"][0], "id": "source-exact", "material": f"material://{BOOK}",
    })
    sources_path.write_text(yaml.safe_dump(sources, sort_keys=False), encoding="utf-8")
    walk = search_index._registered_pdf_claims
    calls = []

    def observe(repo):
        calls.append(repo)
        return walk(repo)

    monkeypatch.setattr(search_index, "_registered_pdf_claims", observe)
    ctx = OpContext(indexed_world, "research.context", "cli", "query", None)
    answer = research_context(ctx, {"query": QUERY, "source": SRC}).payload
    best = answer["primary_material_passages"]["items"][0]
    assert best["material"] == BOOK and best["source_ids"] == [SRC, "source-exact"]
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_context_nonlexical_passages_use_the_requested_mode(indexed_world, monkeypatch, mode):
    embedder = HashEmbedder()
    semantic_builder.build_index(indexed_world, embedder)
    monkeypatch.setattr(search_index, "query_embedder", lambda _: embedder)
    ctx = OpContext(indexed_world, "research.context", "cli", "query", None)
    answer = research_context(ctx, {"query": QUERY, "mode": mode, "source": SRC}).payload
    bucket = answer["primary_material_passages"]
    assert bucket["retrieval_mode"] == mode and bucket["requested_mode"] == mode
    assert bucket["semantic_index_status"] == "current"
    assert bucket["semantic"]["requested_mode"] == mode
    assert bucket["semantic"]["coverage"]["documents_in_scope"] == 2
    assert bucket["semantic"]["integrity"]["offline"] == "verified"
    assert {item["material"] for item in bucket["items"]} == {BOOK, MLE_PDF}
    validate_contract(ROOT, "research-context.schema.json", answer)
    del bucket["semantic"]
    with pytest.raises(ContractValidationError):
        validate_contract(ROOT, "research-context.schema.json", answer)


@pytest.mark.parametrize("status", ["missing", "stale"])
def test_context_hybrid_falls_back_to_the_lexical_passages(indexed_world, status):
    if status == "stale":
        semantic_builder.build_index(indexed_world, HashEmbedder())
        next(text_cache_dir(indexed_world).glob("*/index.json")).write_text("{}", encoding="utf-8")
    flags = ("--source", SRC, "--budget-chars", "20000")
    lexical = _read(indexed_world, *flags)["primary_material_passages"]
    hybrid = _read(indexed_world, *flags, "--mode", "hybrid")["primary_material_passages"]
    assert hybrid["items"] and hybrid["items"] == lexical["items"]
    assert hybrid["retrieval_mode"] == "lexical-fallback"
    assert hybrid["semantic_index_status"] == status
    assert hybrid["semantic"] == {"requested_mode": "hybrid"}


def _digest(slug: str) -> str:
    return hashlib.sha256(slug.encode()).hexdigest()


def _add_claim(
    world: Path, slug: str, contexts: list[str], refs: list[dict] | None = None, **fields: object,
) -> str:
    note_id = f"note-context-{slug}"
    path = world / "knowledge/notes/mathematics" / f"{note_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = {
        "claim_id": f"claim-{slug}", "statement": f"Expected value in {slug}.",
        "claim_sha256": _digest(slug), **fields,
    }
    meta = {
        "id": note_id,
        "type": "note",
        "title": f"Expected value {slug}",
        "contexts": contexts,
        "claims": [claim],
    }
    if refs:
        meta["claim_refs"] = refs
    path.write_text(f"---\n{yaml.safe_dump(meta)}---\n\n# Expected value\n", encoding="utf-8")
    return note_id


def _capture(world: Path, **fields: str) -> str:
    draft = json.dumps(_quote_item(**fields))
    return str(_ok(_los(world, "research-capture", "--record-json", draft, "--json"))["observation_id"])


@pytest.mark.parametrize(("request_fields", "site"), [
    ({"query": " "}, "empty-query"),
    ({"query": "?!"}, "empty-query"),
    ({"query": "a" * 501}, "query-too-long"),
    ({"budget_chars": 999}, "bad-budget"),
    ({"budget_chars": True}, "bad-budget"),
    ({"budget_chars": 20001}, "bad-budget"),
    ({"mode": "graph"}, "bad-mode"),
    ({"source": 1}, "bad-source"),
    ({"concept": ["concept-expected-value"]}, "bad-concept"),
    ({"source": "source-missing"}, "unknown-source"),
    ({"unit": "unit-missing"}, "unknown-unit"),
    ({"workspace": "workspace-missing"}, "unknown-workspace"),
    ({"concept": "concept-missing"}, "unknown-concept"),
])
def test_context_refusal_sites(world, request_fields, site):
    with pytest.raises(WriteRefused) as refused:
        research_context(OpContext(world, "research.context", "cli", "query", None), {
            "query": QUERY, **request_fields,
        })
    assert refused.value.site == f"research.context.{site}"
    assert refused.value.exit_code == 2


def test_workspace_filter_cannot_override_research_delegation(world, monkeypatch):
    obs = world.parent / "observations.json"
    obs.write_text(json.dumps({"now": NOW}), encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(obs))
    with research_broker_context(session_id="11111111-1111-4111-8111-111111111111"):
        with pytest.raises(WriteRefused) as refused:
            research_context(
                OpContext(world, "research.context", "cli", "query", None),
                {"query": QUERY, "workspace": WS_OTHER},
            )
    assert refused.value.site == "research.context.workspace-not-delegated"
    assert refused.value.exit_code == 2


def test_context_keeps_passages_observations_and_claims_separate(indexed_world):
    world = indexed_world
    observation_id = _capture(world)
    authorized = _add_claim(world, "delegated", [WS_DELEGATED])
    _add_claim(world, "independent", [])
    other = _add_claim(world, "other", [WS_OTHER], [{
        "note_id": authorized, "claim_id": "claim-delegated", "relation": "contradicts",
        "source_note_revision": 0, "claim_sha256": _digest("delegated"),
    }])

    answer = _read(world, "--workspace", WS_DELEGATED, "--source", SRC, "--concept", CONCEPT)
    [observation] = answer["private_research_observations"]["items"]
    assert observation["observation_id"] == observation_id
    assert observation["claim_support"] == "unchecked"
    for key in ("primary_material_passages", "canonical_notes_and_claims", "concept_neighbourhood"):
        assert observation_id not in json.dumps(answer[key])
    [claim] = answer["canonical_notes_and_claims"]["items"]
    assert claim["note_id"] == authorized
    assert claim["contexts"] == [WS_DELEGATED]
    assert [(row["referring_note_id"], row["status"]) for row in claim["conflicts"]] == [(other, "current")]
    assert claim["historical_conflicts"] == []
    assert claim["follow_up"] == f"claim-check --note {authorized}"
    assert answer["canonical_notes_and_claims"]["verification_basis"] == (
        "stored-admission-records-and-inventory-freshness"
    )
    assert answer["canonical_notes_and_claims"]["uncontexted_claim_notes"] == 1
    assert answer["concept_neighbourhood"]["seeds"] == [CONCEPT]
    passages = answer["primary_material_passages"]
    assert passages["scope"]["source_id"] == SRC
    best = passages["items"][0]
    assert best["material"] == BOOK and best["source_ids"] == [SRC]
    assert (best["verified_material"], best["navigation"]) == (BOOK, "verified-path")
    assert best["follow_up"] == (
        f'material-span --material "{BOOK}" --pages "pdf p. 1" --extract --compact'
        f' --file-sha256 sha256:{best["sha256"]}'
    )
    assert _ok(_los(world, *shlex.split(best["follow_up"]), "--json"))
    assert best["follow_up"] in answer["next_commands"]

    outside = _read(world, "--workspace", WS_OTHER)
    assert outside["private_research_observations"]["items"] == []
    assert [row["note_id"] for row in outside["canonical_notes_and_claims"]["items"]] == [other]
    assert outside["canonical_notes_and_claims"]["uncontexted_claim_notes"] == 1


def test_context_budget_is_deterministic_and_accounts_for_omissions(indexed_world):
    for number in range(5):
        _add_claim(indexed_world, f"extra-{number}", [])
    _capture(indexed_world)
    full = _read(indexed_world, "--budget-chars", "20000")
    assert set(full["budget"]["omitted"].values()) == {0}
    floor = _read(indexed_world, "--budget-chars", "1000")["budget"]
    assert floor["overflow"] is True
    limit = floor["used_bytes"] + 300
    assert len(canonical_json_bytes(full)) > limit
    flags = ("--budget-chars", str(limit))
    trimmed = _read(indexed_world, *flags)
    assert trimmed == _read(indexed_world, *flags)
    assert trimmed["budget"]["used_bytes"] == len(canonical_json_bytes(trimmed)) <= limit
    assert trimmed["budget"]["limit_bytes"] == limit and trimmed["budget"]["overflow"] is False
    for key, bucket in (
        ("passages", "primary_material_passages"),
        ("observations", "private_research_observations"),
        ("claims", "canonical_notes_and_claims"),
    ):
        kept = trimmed[bucket]["items"]
        before = full[bucket]["items"]
        assert kept == before[:len(kept)]
        assert trimmed["budget"]["omitted"][key] == len(before) - len(kept)
    assert trimmed["budget"]["omitted"]["claims"] > 0


def test_pending_recovery_is_visible_without_recovering(world):
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    _capture(world)
    journal = ResearchStore(world).root / ".journal" / "fedcba98765432101234.json"
    journal.write_text('{"operations":[]}', encoding="utf-8")
    payload = _read(world)
    assert payload["primary_material_passages"]["status"] == "unavailable"
    assert payload["private_research_observations"]["recovery_pending"]
    assert payload["private_research_observations"]["items"] == []
    assert journal.read_text(encoding="utf-8") == '{"operations":[]}'


def test_context_keeps_historical_contradictions_out_of_current_ones(indexed_world):
    world = indexed_world
    target = _add_claim(world, "target", [])
    pin = {"note_id": target, "claim_id": "claim-target", "relation": "contradicts", "source_note_revision": 0}
    current = _add_claim(world, "current", [], [{**pin, "claim_sha256": _digest("target")}])
    changed = _add_claim(world, "changed", [], [{**pin, "claim_sha256": _digest("before-edit")}])
    _add_claim(world, "dangling", [], [{
        **pin, "claim_id": "claim-removed", "claim_sha256": _digest("removed"),
    }])

    items = _read(world)["canonical_notes_and_claims"]["items"]
    [claim] = [item for item in items if item["note_id"] == target]
    assert [(row["referring_note_id"], row["status"]) for row in claim["conflicts"]] == [(current, "current")]
    assert [(row["referring_note_id"], row["status"]) for row in claim["historical_conflicts"]] == [
        (changed, "changed"),
    ]
    assert "claim-removed" not in json.dumps(items)


def test_passage_follow_up_opens_the_verified_copy_or_discloses_none(indexed_world):
    world = indexed_world
    materials = world.parent / "materials"
    book_sha = hashlib.sha256((materials / BOOK).read_bytes()).hexdigest()
    assert hashlib.sha256((materials / OTHER_BOOK).read_bytes()).hexdigest() == book_sha
    (materials / BOOK).unlink()

    answer = _read(world)
    passages = answer["primary_material_passages"]
    [best] = [item for item in passages["items"] if (item["sha256"], item["page"]) == (book_sha, 1)]
    assert (best["verified_material"], best["navigation"]) == (OTHER_BOOK, "verified-path")
    assert f'--material "{OTHER_BOOK}"' in best["follow_up"]
    opened = _ok(_los(world, *shlex.split(best["follow_up"]), "--json"))
    assert "Expected value weights outcomes" in json.dumps(opened)
    assert passages["freshness"] == {"matches_text_cache": True, "changed_documents": 0}
    assert passages["scan_truncated"] is False
    assert passages["coverage"]["documents_indexed"] >= 1

    materials.rename(world.parent / "materials-away")
    unverified = _read(world)["primary_material_passages"]["items"]
    assert unverified and all(
        (item["verified_material"], item["navigation"], item["follow_up"]) == (None, "no-verified-path", None)
        for item in unverified
    )
    assert not any(command.startswith("material-span") for command in _read(world)["next_commands"])


def test_search_bibliography_follows_the_verified_copy_when_the_indexed_path_is_stale(indexed_world):
    world = indexed_world
    sources_path = world / "sources/sources.yaml"
    sources = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    source = sources["sources"][0]
    source["material"] = f"material://{BOOK}"
    materials = world.parent / "materials"
    (materials / ".flat/source-copy").symlink_to("../source-other", target_is_directory=True)
    sources["sources"].append({
        **source, "id": "source-copy", "title": "Registered Copy", "material": "material://source-copy/copy.pdf",
    })
    sources_path.write_text(yaml.safe_dump(sources, sort_keys=False), encoding="utf-8")
    sha = hashlib.sha256((materials / BOOK).read_bytes()).hexdigest()

    before = search_index.execute_search(world, QUERY)
    original = next(hit for hit in before.hits if hit["sha256"] == sha)
    assert original["bibliographic"]["source_ids"] == [SRC]

    (materials / BOOK).write_bytes((materials / MLE_PDF).read_bytes())
    after = search_index.execute_search(world, QUERY)
    hit = next(hit for hit in after.hits if hit["sha256"] == sha)
    assert hit["material"] == original["material"] == BOOK
    assert hit["material_reference"]["material"] == OTHER_BOOK
    assert hit["material_reference"]["file_sha256"] == f"sha256:{sha}"
    assert hit["bibliographic"]["source_ids"] == ["source-copy"]
    assert hit["title"] == "Registered Copy"
    assert before.observations_sha256 != after.observations_sha256


def test_previews_mark_truncation_keep_qualifications_and_count_unreadable_records(indexed_world):
    world = indexed_world
    long_statement = "Expected value weights outcome values by probabilities. " + "x" * 300
    conditions = {"dataset": "synthetic book", "assumptions": ["finite support"]}
    observation_id = _capture(world, statement=long_statement, conditions=conditions)
    _add_claim(world, "qualified", [], limitations="Holds for finite support. " + "y" * 300)
    bad = ResearchStore(world).root / "observations" / f"obs-{'f' * 24}.json"
    bad.write_text('{"corrupt": NaN}', encoding="utf-8")

    answer = _read(world)
    private = answer["private_research_observations"]
    assert private["unreadable_records"] == 1
    [observation] = private["items"]
    # RECE D5: a printed prefix keeps the statement with its qualifications.
    assert list(observation)[:5] == [
        "observation_id", "statement", "qualifications", "truncated", "inspect_required"]
    assert observation["statement"] == long_statement[:300]
    assert observation["truncated"] == ["statement"] and observation["inspect_required"] is True
    assert observation["qualifications"] == {
        "conditions": conditions, "limitations": "Bounded synthetic test excerpt.",
    }
    assert observation["follow_up"] == f"research-inspect {observation_id}"
    assert observation["follow_up"] in answer["next_commands"]
    inspected = _ok(_los(world, *shlex.split(observation["follow_up"]), "--json"))
    assert inspected["observation"]["statement"] == long_statement
    assert list(inspected)[:4] == ["schema_version", "contract", "status", "observation"]
    assert list(inspected["observation"])[:4] == [
        "observation_id", "statement", "conditions", "limitations"]
    [claim] = answer["canonical_notes_and_claims"]["items"]
    assert claim["truncated"] == ["limitations"] and claim["inspect_required"] is True
    assert claim["qualifications"]["conditions"] is None
    assert len(claim["qualifications"]["limitations"]) == 300


def test_budget_counts_serialized_utf8_bytes_and_reports_overflow(world):
    query = "ä" * 500
    answer = _ok(_los(world, "research-context", query, "--budget-chars", "1000", "--json"))
    validate_contract(ROOT, "research-context.schema.json", answer)
    serialized = canonical_json_bytes(answer)
    assert answer["budget"]["used_bytes"] == len(serialized) > 1000
    assert len(serialized.decode("utf-8")) < len(serialized)
    assert answer["budget"]["overflow"] is True
    assert answer["query"] == query
