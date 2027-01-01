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

from learning_os.adapters.obsidian_chat_gemini_read import ReadEndpoint
from learning_os.app.context import OpContext
from learning_os.app.handlers.research_context import research_context
from learning_os.domain.failures import OutOfScope, WriteRefused
from learning_os.store.contracts.gateway import research_broker_context
from learning_os.store.contracts.json_schema import ContractValidationError, validate_contract
from learning_os.store.materials import search_index, semantic_runtime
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


def test_context_searches_by_words_and_meaning_without_an_option(indexed_world):
    default = _los(indexed_world, "research-context", QUERY, "--json")
    hybrid = _los(indexed_world, "research-context", QUERY, "--mode", "hybrid", "--json")
    answer = _ok(default)
    assert _ok(hybrid) == answer
    assert hybrid.stdout == default.stdout
    validate_contract(ROOT, "research-context.schema.json", answer)
    assert answer["primary_material_passages"]["requested_mode"] == "hybrid"
    lexical = _ok(_los(indexed_world, "research-context", QUERY, "--mode", "lexical", "--json"))
    bucket = lexical["primary_material_passages"]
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

    def observe(repo, *, observe_path=None):
        calls.append(repo)
        return walk(repo, observe_path=observe_path)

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
        assert [item for item in before if item in kept] == kept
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

    items = _read(world, "--budget-chars", "20000")["canonical_notes_and_claims"]["items"]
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
    # D1 excludes live hits without any verified location.
    unavailable = _read(world)
    passages = unavailable["primary_material_passages"]
    assert passages["items"] == []
    assert passages["coverage"]["scope_complete"] is False
    assert not any(command.startswith("material-span") for command in unavailable["next_commands"])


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
    assert original["material"] == BOOK
    assert hit["material"] == hit["material_reference"]["material"] == OTHER_BOOK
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


# RECE Phase 2c: qualified statement units (research-context-v2) and compact inspect.

def _read_v2(world: Path, *flags: str, query: str = QUERY) -> dict:
    answer = _ok(_los(world, "research-context", query, "--qualified", *flags, "--json"))
    validate_contract(ROOT, "research-context-v2.schema.json", answer)
    return answer


def _unit_is_whole_or_withheld(unit: dict) -> None:
    for name, key in (("statement", "text"), ("conditions", "conditions"), ("limitations", "limitations")):
        assert (unit[key] is None) == (name in unit["truncated"])


def test_qualified_context_delivers_whole_units_that_v1_would_cut(indexed_world):
    world = indexed_world
    statement = "Expected value weights outcome values by probabilities. " + "s" * 600
    conditions = {"dataset": "d" * 200, "notes": "n" * 500, "assumptions": ["finite support"]}
    limitations = "Holds for finite support only. " + "l" * 300
    observation_id = _capture(world, statement=statement, conditions=conditions, limitations=limitations)
    _add_claim(world, "bare", [])

    legacy = _read(world)["private_research_observations"]["items"][0]
    assert legacy["truncated"] == ["statement", "conditions", "limitations"]  # v1 unchanged

    answer = _read_v2(world, "--budget-chars", "20000")
    assert answer["contract"] == "research-context-v2"
    [item] = answer["private_research_observations"]["items"]
    assert item["statement"] == {
        "text": statement, "conditions": conditions, "limitations": limitations, "truncated": []}
    assert item["inspect_required"] is False
    assert item["follow_up"] == f"research-inspect {observation_id} --compact"
    # The observed consumer selection {id, statement} now keeps the qualifications (Q16).
    selected = {key: item[key] for key in ("observation_id", "statement")}
    assert selected["statement"]["conditions"] == conditions
    assert selected["statement"]["limitations"] == limitations
    [claim] = answer["canonical_notes_and_claims"]["items"]
    assert claim["statement"] == {
        "text": "Expected value in bare.", "conditions": {}, "limitations": "", "truncated": []}
    assert claim["inspect_required"] is False and "qualifications" not in claim


def test_qualified_unit_over_the_cap_is_withheld_whole_and_inspected_first(indexed_world):
    world = indexed_world
    statement = "Expected value weights outcome values by probabilities. " + "x" * 1900
    observation_id = _capture(world, statement=statement, limitations="L" * 1000)
    answer = _read_v2(world, "--budget-chars", "20000")
    [item] = answer["private_research_observations"]["items"]
    assert item["statement"] == {
        "text": None, "conditions": {}, "limitations": None, "truncated": ["statement", "limitations"]}
    _unit_is_whole_or_withheld(item["statement"])
    assert item["inspect_required"] is True
    assert answer["next_commands"][0] == item["follow_up"]
    full = _ok(_los(world, *shlex.split(item["follow_up"]), "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", full)
    assert full["observation_id"] == observation_id
    assert full["statement"] == {
        "text": statement, "conditions": {}, "limitations": "L" * 1000, "truncated": []}


def test_qualified_budget_drops_whole_items_never_fields(indexed_world):
    for number in range(4):
        _capture(indexed_world, statement=f"Expected value weights outcome values case {number}. " + "q" * 400)
    full = _read_v2(indexed_world, "--budget-chars", "20000")
    trimmed = _read_v2(indexed_world, "--budget-chars", "4000")
    assert trimmed == _read_v2(indexed_world, "--budget-chars", "4000")
    kept = trimmed["private_research_observations"]["items"]
    before = full["private_research_observations"]["items"]
    assert kept == before[:len(kept)] and len(kept) < len(before)
    assert trimmed["budget"]["omitted"]["observations"] == len(before) - len(kept)
    assert trimmed["budget"]["used_bytes"] == len(canonical_json_bytes(trimmed)) <= 4000
    for item in kept:
        assert item["statement"]["truncated"] == [] and item["statement"]["text"].endswith("q" * 400)


def test_qualified_statement_withholds_only_nonempty_fields():
    from learning_os.app.handlers.research import qualified_statement

    whole = qualified_statement("ä" * 10, {"split": "s"}, "", max_bytes=1000)
    assert whole == {"text": "ä" * 10, "conditions": {"split": "s"}, "limitations": "", "truncated": []}
    tight = qualified_statement("ä" * 10, {"split": "s"}, "", max_bytes=len(canonical_json_bytes(whole)) - 1)
    assert tight == {"text": None, "conditions": None, "limitations": "", "truncated": ["statement", "conditions"]}
    assert qualified_statement("t", None, None, max_bytes=None)["conditions"] == {}


def _revision_state(**overrides: object) -> dict:
    state: dict[str, object] = {
        "observation_id": "obs-" + "a" * 24, "record_sha256": "b" * 64, "lifecycle_state": "active",
        "semantic_review": "unreviewed", "canonical_status": "promoted",
        "canonical_links": [{"note_id": "note-a", "relation": "preserves"}],
        "claim_support": "unchecked", "material_freshness": "current",
        "source_identity": [
            {"anchor_id": "anc-1", "source_id": "s", "material_relpath": "m.pdf", "expected_sha256": "c" * 64,
             "observed_sha256": "c" * 64, "source_identity": "current", "material_freshness": "current"},
            {"anchor_id": "anc-2", "source_id": "s", "material_relpath": "n.pdf", "expected_sha256": "d" * 64,
             "observed_sha256": "d" * 64, "source_identity": "current", "material_freshness": "current"},
        ],
    }
    state.update(overrides)
    return state


@pytest.mark.parametrize(("field", "value"), [
    ("record_sha256", "e" * 64),
    ("lifecycle_state", "superseded"),
    ("semantic_review", "reviewed-private"),
    ("canonical_status", "derived"),
    ("canonical_links", [{"note_id": "note-a", "relation": "preserves"},
                         {"note_id": "note-b", "relation": "preserves"}]),
    ("claim_support", "supported"),
    ("material_freshness", "stale"),
    ("source_identity", [{"anchor_id": "anc-1", "source_id": "s", "material_relpath": "m.pdf",
                          "expected_sha256": "c" * 64, "observed_sha256": None,
                          "source_identity": "missing", "material_freshness": "missing"}]),
])
def test_revision_names_every_scientific_state_dependency(field, value):
    from learning_os.app.handlers.research import observation_revision

    base = observation_revision(**_revision_state())
    assert len(base) == 64 and base == observation_revision(**_revision_state())
    reordered = _revision_state()
    reordered["source_identity"] = list(reversed(reordered["source_identity"]))  # type: ignore[call-overload]
    assert observation_revision(**reordered) == base
    assert observation_revision(**_revision_state(**{field: value})) != base


def test_compact_inspect_is_the_full_unit_with_the_inspect_state_revision(indexed_world):
    from learning_os.app.handlers.research import observation_revision

    world = indexed_world
    conditions = {"dataset": "synthetic book", "assumptions": ["finite support"]}
    observation_id = _capture(world, conditions=conditions)
    compact = _ok(_los(world, "research-inspect", observation_id, "--compact", "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", compact)
    assert compact == _ok(_los(world, "research-inspect", observation_id, "--compact", "--json"))
    full = _ok(_los(world, "research-inspect", observation_id, "--json"))
    validate_contract(ROOT, "research-inspect.schema.json", full)
    assert full["contract"] == "research-inspect-v1"
    record = full["observation"]
    assert compact["statement"] == {
        "text": record["statement"], "conditions": conditions, "limitations": record["limitations"],
        "truncated": []}
    for key in ("lifecycle_state", "semantic_review", "canonical_status", "claim_support", "material_freshness"):
        assert compact[key] == full[key]
    assert compact["source_ids"] == sorted({anchor["source_id"] for anchor in full["anchors"]})
    assert compact["revision"] == observation_revision(
        observation_id=observation_id, record_sha256=record["record_sha256"],
        lifecycle_state=full["lifecycle_state"], semantic_review=full["semantic_review"],
        canonical_status=full["canonical_status"], canonical_links=full["canonical_links"],
        claim_support=full["claim_support"], material_freshness=full["material_freshness"],
        source_identity=full["source_identity"])
    assert compact["follow_up"] == f"research-inspect {observation_id}"
    assert len(canonical_json_bytes(compact)) < len(canonical_json_bytes(full))


def test_compact_inspect_refuses_primary_verification_and_degrades_in_its_own_contract(world):
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    observation_id = _capture(world)
    refused = _los(world, "research-inspect", observation_id, "--compact", "--verify-primary", "--json")
    assert refused.returncode == 2 and "--compact cannot be combined" in refused.stderr
    from learning_os.app.handlers.research import research_inspect
    with pytest.raises(WriteRefused) as direct:
        research_inspect(OpContext(world, "research.inspect", "cli", "query", None),
                         {"observation": observation_id, "compact": True, "verify_primary": True})
    assert direct.value.site == "research.inspect.compact-verify-primary" and direct.value.exit_code == 2
    journal = ResearchStore(world).root / ".journal" / "fedcba98765432101234.json"
    journal.write_text('{"operations":[]}', encoding="utf-8")
    degraded = _ok(_los(world, "research-inspect", observation_id, "--compact", "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", degraded)
    assert degraded["contract"] == "research-inspect-compact-v1"
    assert degraded["status"] == "recovery-required" and degraded["recovery_pending"] is True
    assert degraded["statement"] is None and degraded["revision"] is None
    assert journal.read_text(encoding="utf-8") == '{"operations":[]}'


def test_compact_inspect_handles_unauthorized_stale_and_superseded(world, monkeypatch):
    if shutil.which("pdftotext") is None:
        pytest.skip("pdftotext missing")
    from learning_os.app.handlers.research import research_inspect

    obs_allowed = _capture(
        world,
        conditions={"dataset": "d", "notes": "n", "assumptions": ["finite support"]},
        limitations="Bounded cohort.",
    )
    del_path = world / "system" / "contracts" / "delegations" / "research-observer.yaml"
    orig_deleg = del_path.read_text(encoding="utf-8")
    deleg = yaml.safe_load(orig_deleg)
    del_path.write_text(
        yaml.safe_dump(dict(deleg, allowed_workspaces=[WS_DELEGATED, WS_OTHER]), sort_keys=False),
        encoding="utf-8",
    )
    try:
        obs_other = _capture(world, workspace_id=WS_OTHER, statement="Other workspace observation.")
    finally:
        del_path.write_text(orig_deleg, encoding="utf-8")

    obs_clock = world.parent / "observations.json"
    obs_clock.write_text(json.dumps({"now": NOW}), encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(obs_clock))
    with research_broker_context(session_id="11111111-1111-4111-8111-111111111111"):
        with pytest.raises(OutOfScope) as refused:
            research_inspect(
                OpContext(world, "research.inspect", "cli", "query", None),
                {"observation": obs_other, "compact": True},
            )
    assert refused.value.site == "research.inspect.workspace-not-delegated"

    baseline = _ok(_los(world, "research-inspect", obs_allowed, "--compact", "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", baseline)
    assert baseline["lifecycle_state"] == "active"
    assert baseline["material_freshness"] == "current"

    obs_newer = _capture(world, statement="Superseding observation.", supersedes=obs_allowed)
    store = ResearchStore(world)
    superseded_evt = {
        "schema_version": 1,
        "event_id": "evt-" + hashlib.sha256(f"superseded\0{obs_allowed}".encode()).hexdigest()[:24],
        "observation_id": obs_allowed,
        "event_type": "superseded",
        "occurred_at": NOW,
        "actor_kind": "human",
        "note": "Superseded in compact inspect test",
        "target_obs_id": obs_newer,
        "runtime_provenance": {
            "ingress": "cli",
            "broker_profile": None,
            "channel": "operator",
            "session_id": "operator-cli",
            "delegation_sha256": "0" * 64,
            "recorded_at": NOW,
        },
        "key": f"superseded:{obs_allowed}",
    }
    validate_contract(ROOT, "research-lifecycle-event.schema.json", superseded_evt)
    with store.locked(create=True, shared=False, recover=False):
        store._journal.append_jsonl_line(f"lifecycle/{obs_allowed}.jsonl", superseded_evt, superseded_evt["key"])
    superseded = _ok(_los(world, "research-inspect", obs_allowed, "--compact", "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", superseded)
    assert superseded["lifecycle_state"] == "superseded"
    assert superseded["material_freshness"] == "current"
    assert superseded["revision"] != baseline["revision"]

    (world.parent / "materials" / BOOK).write_bytes(b"%PDF-1.4\n%%mutated\n")
    stale = _ok(_los(world, "research-inspect", obs_allowed, "--compact", "--json"))
    validate_contract(ROOT, "research-inspect-compact.schema.json", stale)
    assert stale["lifecycle_state"] == "superseded"
    assert stale["material_freshness"] == "stale"
    assert stale["revision"] != superseded["revision"]


# RECE Phase 2a: --include runs only the selected retrieval owners.

_OWNERS = {"passages": "_passages", "observations": "_observations", "claims": "_claims",
           "concepts": "neighbourhood"}
_BUCKETS = {"passages": "primary_material_passages", "observations": "private_research_observations",
            "claims": "canonical_notes_and_claims", "concepts": "concept_neighbourhood"}


def _spy_owners(monkeypatch) -> list[str]:
    from learning_os.app.handlers import research_context as module

    called: list[str] = []
    for category, name in _OWNERS.items():
        real = getattr(module, name)

        def spy(*args, _real=real, _category=category, **kwargs):
            called.append(_category)
            return _real(*args, **kwargs)
        monkeypatch.setattr(module, name, spy)
    return called


def _direct(world: Path, **fields: object) -> dict:
    return research_context(OpContext(world, "research.context", "cli", "query", None),
                            {"query": QUERY, **fields}).payload


_COMBOS = [combo for size in range(1, 5) for combo in __import__("itertools").combinations(_OWNERS, size)]


@pytest.mark.parametrize("combo", _COMBOS, ids=["+".join(c) for c in _COMBOS])
def test_include_runs_exactly_the_selected_owners(indexed_world, monkeypatch, combo):
    _capture(indexed_world)
    called = _spy_owners(monkeypatch)
    answer = _direct(indexed_world, include=[",".join(combo)])
    validate_contract(ROOT, "research-context-v2.schema.json", answer)
    assert answer["contract"] == "research-context-v2"
    assert sorted(called) == sorted(combo)
    for category, bucket in _BUCKETS.items():
        assert (answer[bucket].get("requested") is False) == (category not in combo)
    for category in set(_OWNERS) - set(combo) - {"concepts"}:
        assert answer[_BUCKETS[category]] == {"requested": False, "items": []}
        assert answer["budget"]["omitted"][category] == 0
    if "concepts" not in combo:
        assert answer["concept_neighbourhood"] == {"requested": False}
    if "observations" in combo:
        assert answer["private_research_observations"]["items"][0]["statement"]["truncated"] == []


def test_include_flags_repeat_and_union_on_the_cli(indexed_world):
    _capture(indexed_world)
    repeated = _ok(_los(indexed_world, "research-context", QUERY, "--include", "observations",
                        "--include", "claims,observations", "--json"))
    validate_contract(ROOT, "research-context-v2.schema.json", repeated)
    assert repeated["primary_material_passages"] == {"requested": False, "items": []}
    assert repeated["concept_neighbourhood"] == {"requested": False}
    assert repeated["private_research_observations"]["items"]
    assert repeated["canonical_notes_and_claims"]["verification_basis"]


@pytest.mark.parametrize("include", [["bogus"], [""], ["passages,"], ["passages", " "], [1], "passages"])
def test_include_refuses_unknown_or_empty_categories(world, include):
    with pytest.raises(WriteRefused) as refused:
        _direct(world, include=include)
    assert refused.value.site == "research.context.bad-include" and refused.value.exit_code == 2


def test_excluded_passages_never_reach_retrieval_even_in_hybrid_mode(world, monkeypatch):
    from learning_os.app.handlers import research_context as module

    def boom(*args, **kwargs):
        raise AssertionError("passage retrieval or semantic initialization ran")
    monkeypatch.setattr(module, "execute_search", boom)
    monkeypatch.setattr(semantic_runtime, "query_embedder", boom)
    monkeypatch.setattr(semantic_runtime, "_runtime", boom)
    answer = _direct(world, include=["observations"], mode="hybrid", source=SRC)
    validate_contract(ROOT, "research-context-v2.schema.json", answer)
    assert answer["primary_material_passages"] == {"requested": False, "items": []}


def test_excluded_category_keeps_scope_validation(world, monkeypatch):
    called = _spy_owners(monkeypatch)
    with pytest.raises(WriteRefused) as refused:
        _direct(world, include=["passages"], workspace="workspace-missing")
    assert refused.value.site == "research.context.unknown-workspace" and called == []


def test_excluded_concepts_stay_unrequested_through_budget_overflow(world, monkeypatch):
    called = _spy_owners(monkeypatch)
    answer = _direct(world, query="ä" * 500, include=["claims"], budget_chars=1000)
    validate_contract(ROOT, "research-context-v2.schema.json", answer)
    assert called == ["claims"]
    assert answer["budget"]["overflow"] is True
    assert answer["concept_neighbourhood"] == {"requested": False}
    assert answer["budget"]["used_bytes"] == len(canonical_json_bytes(answer))


def test_gemini_can_open_a_verified_page_from_real_research_context(indexed_world):
    (indexed_world / "tools/los.py").symlink_to(ROOT / "tools/los.py")
    endpoint = ReadEndpoint(indexed_world, "", "", "")
    result = json.loads(endpoint.read({"operation": "research-context", "argument": QUERY}))
    passage = result["primary_material_passages"]["items"][0]
    material = passage["verified_material"]
    assert material and endpoint.digests[material] == passage["sha256"]
    page = endpoint.read({"operation": "material-span", "argument": material})
    assert "Expected value weights outcomes by probabilities." in page


def test_page_guide_is_ranked_scoped_and_budgeted(indexed_world):
    def read(*extra):
        data = _ok(_los(indexed_world, "research-context", "filler", "--page-guide",
                        "--include", "passages", *extra))
        validate_contract(ROOT, "research-context-v3.schema.json", data)
        assert data["budget"]["used_bytes"] == len(canonical_json_bytes(data))
        return data

    answer = read("--budget-chars", "20000")
    first, = answer["primary_material_passages"]["items"]
    guide, = answer["page_guide"]
    assert guide["rank"] == first["rank"] and first["page"] == 1
    assert first["verified_material"] == MLE_PDF
    assert [row["page"] for row in guide["alternatives"]] == [2, 3, 4]
    assert guide["omitted"] == 6
    for alt in guide["alternatives"]:
        assert f"Filler page {alt['page']}" in alt["snippet"]
        assert alt["pages"] == f"pdf p. {alt['page']}"
    smaller = read("--budget-chars", str(answer["budget"]["used_bytes"] - 10))
    row, = smaller["page_guide"]
    assert row["omitted"] + len(row["alternatives"]) == 9
    # Redundant navigation commands can also give way before guide rows.
    smaller = read("--budget-chars", str(answer["budget"]["used_bytes"] - 300))
    assert len(smaller["page_guide"][0]["alternatives"]) < 3
    assert smaller["primary_material_passages"] == answer["primary_material_passages"]
    assert read("--budget-chars", "1000")["page_guide"] == []
    legacy = _ok(_los(indexed_world, "research-context", "filler", "--include", "passages"))
    assert "page_guide" not in legacy and legacy["contract"] == "research-context-v2"
    assert first["page"] == legacy["primary_material_passages"]["items"][0]["page"]
    (indexed_world.parent / "materials" / MLE_PDF).write_bytes(b"changed")
    assert read()["page_guide"] == []


def test_an_excerpt_the_machine_read_says_so(indexed_world, monkeypatch):
    search = "learning_os.app.handlers.research_context.execute_search"
    real = search_index.execute_search

    def marked(*args, **kwargs):
        result = real(*args, **kwargs)
        result.hits[0]["machine_read"] = True
        return result

    monkeypatch.setattr(search, marked)
    data = _direct(indexed_world, query="filler", include=["passages"])
    validate_contract(ROOT, "research-context-v2.schema.json", data)
    first, *others = data["primary_material_passages"]["items"]
    assert first["snippet"].startswith("[read by machine] ")
    assert others and not any(row["snippet"].startswith("[read") for row in others)


def test_page_guide_keeps_owner_boundaries(indexed_world, monkeypatch):
    called = _spy_owners(monkeypatch)
    data = _direct(indexed_world, page_guide=True, include=["concepts"])
    validate_contract(ROOT, "research-context-v3.schema.json", data)
    assert called == ["concepts"] and data["page_guide"] == []
    assert data["primary_material_passages"]["requested"] is False
    data = _direct(indexed_world, page_guide=True, source=SRC, mode="hybrid")
    validate_contract(ROOT, "research-context-v3.schema.json", data)
    bucket = data["primary_material_passages"]
    assert bucket["retrieval_mode"] == "lexical-fallback"
    assert all(SRC in hit["source_ids"] for hit in bucket["items"])
    assert [g["rank"] for g in data["page_guide"]] == [h["rank"] for h in bucket["items"]]


# ---------------------------------------------------------------------------
# P1: lifecycle-aware claim eligibility and qualification-aware matching
# ---------------------------------------------------------------------------


def _nclaim(slug: str, statement: str, **fields: object) -> dict[str, object]:
    return {"claim_id": f"claim-{slug}", "statement": statement,
            "claim_sha256": _digest(slug), **fields}


def _write_note(world: Path, note_id: str, *, claims: list[dict] | None = None,
                **meta: object) -> None:
    path = world / "knowledge/notes/mathematics" / f"{note_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    document: dict[str, object] = {"id": note_id, "type": "note",
                                  "title": f"Note {note_id}", **meta}
    if claims is not None:
        document["claims"] = claims
    path.write_text("---\n" + yaml.safe_dump(document) + "---\n\n# " + note_id + "\n",
                    encoding="utf-8")


def _read_query(world: Path, query: str, *flags: str) -> dict:
    answer = _ok(_los(world, "research-context", query, *flags, "--json"))
    validate_contract(ROOT, "research-context.schema.json", answer)
    return answer


def test_claims_eligibility_excludes_deprecated_superseded_notes_and_superseded_claims(world):
    _write_note(world, "note-life-deprecated", state="deprecated",
                claims=[_nclaim("life-deprecated", "Expected value in a deprecated note.")])
    _write_note(world, "note-life-retired",
                claims=[_nclaim("life-retired", "Expected value in a retired note.")])
    _write_note(world, "note-life-replacement", supersedes=["note-life-retired"],
                claims=[_nclaim("life-replacement", "Expected value in the replacement note.")])
    _write_note(world, "note-life-active", claims=[
        _nclaim("life-current", "Expected value in the active note."),
        _nclaim("life-older", "Expected value in the superseded claim."),
    ])
    _write_note(world, "note-life-superseder", claims=[
        _nclaim("life-superseding", "Expected value in the superseding claim.",
                supersedes_claim={"note_id": "note-life-active", "claim_id": "claim-life-older",
                                  "claim_sha256": _digest("life-older")}),
    ])

    answer = _read(world)
    bucket = answer["canonical_notes_and_claims"]
    ids = {(item["note_id"], item["claim_id"]) for item in bucket["items"]}
    assert ("note-life-deprecated", "claim-life-deprecated") not in ids
    assert ("note-life-retired", "claim-life-retired") not in ids
    assert ("note-life-active", "claim-life-older") not in ids
    assert ("note-life-active", "claim-life-current") in ids
    assert ("note-life-replacement", "claim-life-replacement") in ids
    assert ("note-life-superseder", "claim-life-superseding") in ids
    assert bucket["historical_excluded"] == {
        "deprecated_notes": 1, "superseded_notes": 1, "superseded_claims": 1,
    }
    # History stays reachable through the explicit per-note read.
    checked = _ok(_los(world, "claim-check", "--note", "note-life-deprecated", "--json"))
    assert [row["claim_id"] for row in checked["claims"]] == ["claim-life-deprecated"]


def test_a_stale_supersedes_claim_pin_does_not_hide_the_claim(world):
    _write_note(world, "note-pin-target",
                claims=[_nclaim("pin-target", "Expected value in the pinned note.")])
    _write_note(world, "note-pin-writer", claims=[
        _nclaim("pin-writer", "Expected value in the rewriting note.",
                supersedes_claim={"note_id": "note-pin-target", "claim_id": "claim-pin-target",
                                  "claim_sha256": _digest("not-the-pinned-digest")}),
    ])
    items = _read(world)["canonical_notes_and_claims"]["items"]
    ids = {item["claim_id"] for item in items}
    assert "claim-pin-target" in ids
    assert _read(world)["canonical_notes_and_claims"]["historical_excluded"]["superseded_claims"] == 0


def test_claim_matching_reads_assumptions_and_limitations_and_reports_matched_in(world):
    _write_note(world, "note-qual-limit", claims=[
        _nclaim("qual-limit", "Expected value has a bound.",
                limitations="The inequality fails for heavy-tailed variables."),
    ])
    _write_note(world, "note-qual-assume", claims=[
        _nclaim("qual-assume", "Expected value exists.",
                conditions={"assumptions": ["finite second moment"]}),
    ])
    _write_note(world, "note-qual-headline", claims=[
        _nclaim("qual-headline", "Heavy-tailed variables break expectation bounds."),
    ])

    by_limit = _read_query(world, "heavy-tailed variables")
    items = by_limit["canonical_notes_and_claims"]["items"]
    assert [item["claim_id"] for item in items] == ["claim-qual-headline", "claim-qual-limit"]
    assert items[0]["matched_in"] == ["statement"]
    assert items[1]["matched_in"] == ["limitations"]

    by_assumption = _read_query(world, "finite second moment")
    [assumed] = by_assumption["canonical_notes_and_claims"]["items"]
    assert assumed["claim_id"] == "claim-qual-assume"
    assert assumed["matched_in"] == ["conditions"]

    by_statement = _read_query(world, "break expectation bounds")
    [headline] = by_statement["canonical_notes_and_claims"]["items"]
    assert headline["claim_id"] == "claim-qual-headline"
    assert headline["matched_in"] == ["statement"]


def test_contradiction_from_a_deprecated_note_is_historical_not_current(world):
    _write_note(world, "note-health-target",
                claims=[_nclaim("health-target", "Expected value is always finite.")])
    _write_note(world, "note-health-deprecated", state="deprecated",
                claims=[_nclaim("health-old", "Expected value can diverge.")],
                claim_refs=[{
                    "note_id": "note-health-target", "claim_id": "claim-health-target",
                    "source_note_revision": 0, "claim_sha256": _digest("health-target"),
                    "relation": "contradicts",
                }])
    items = _read(world)["canonical_notes_and_claims"]["items"]
    target = next(item for item in items if item["claim_id"] == "claim-health-target")
    assert target["conflicts"] == []
    [historical] = target["historical_conflicts"]
    assert historical["applicability"] == "current" and historical["referring_lifecycle"] == "deprecated"
    assert [(row["referring_note_id"], row["status"])
            for row in target["historical_conflicts"]] == [("note-health-deprecated", "historical")]


# RECE Phase 2: category-aware budgeting (states, recovery commands, fair split).

_BUDGET_BUCKET_KEYS = {
    "passages": "primary_material_passages",
    "observations": "private_research_observations",
    "claims": "canonical_notes_and_claims",
}


def _assert_budget_accounting(answer: dict, limit: int, full: dict) -> None:
    budget = answer["budget"]
    assert budget["limit_bytes"] == limit
    assert budget["used_bytes"] == len(canonical_json_bytes(answer))
    if budget["overflow"]:
        assert budget["used_bytes"] > limit
    else:
        assert budget["used_bytes"] <= limit
    assert set(budget["states"]) == {"passages", "observations", "claims", "concepts"}
    assert set(budget["recovery"]) <= set(_BUDGET_BUCKET_KEYS) | {"concepts"}
    for name, key in _BUDGET_BUCKET_KEYS.items():
        kept = answer[key]["items"]
        state = budget["states"][name]
        if state == "not-requested":
            assert answer[key] == {"requested": False, "items": []}
            assert budget["omitted"][name] == 0 and name not in budget["recovery"]
            continue
        before = full[key]["items"]
        assert [item for item in before if item in kept] == kept
        assert budget["omitted"][name] == len(before) - len(kept)
        if state == "delivered":
            assert kept == before
        elif state == "partial":
            assert 0 < len(kept) < len(before)
        elif state == "omitted":
            assert kept == [] and before
        elif state == "empty":
            assert before == [] and kept == []
        if state in ("partial", "omitted"):
            if name in budget["recovery"]:
                command = budget["recovery"][name]
                assert f"--include {name}" in command and "--budget-chars 20000" in command
            else:
                assert "20000" in budget["recovery_note"]
        else:
            assert name not in budget["recovery"]


def test_budget_allocates_fairly_and_offers_executable_recovery(indexed_world):
    world = indexed_world
    for number in range(5):
        _add_claim(world, f"fair-{number}", [])
    _capture(world)
    full = _read(world, "--budget-chars", "20000")
    assert full["budget"]["states"] == {
        "passages": "delivered", "observations": "delivered",
        "claims": "delivered", "concepts": "delivered",
    }
    assert set(full["budget"]["omitted"].values()) == {0}
    assert full["budget"]["recovery"] == {}
    limits = (1000, 6000, 8000, 20000)
    first = [_read(world, "--budget-chars", str(limit)) for limit in limits]
    assert first == [_read(world, "--budget-chars", str(limit)) for limit in limits]
    for limit, answer in zip(limits, first, strict=True):
        _assert_budget_accounting(answer, limit, full)
    squeezed = first[1]
    assert squeezed["budget"]["states"]["claims"] == "partial"
    assert squeezed["budget"]["states"]["passages"] == "delivered"
    assert len(squeezed["canonical_notes_and_claims"]["items"]) >= 2
    command = squeezed["budget"]["recovery"]["claims"]
    assert shlex.split(command) == ["research-context", "--include", "claims", "--budget-chars",
                                    "20000", "--", QUERY]
    recovered = _ok(_los(world, *shlex.split(command)))
    validate_contract(ROOT, "research-context-v2.schema.json", recovered)
    # The recovery call uses the qualified (v2) shape; the ranking and claims match.
    assert [item["claim_id"] for item in recovered["canonical_notes_and_claims"]["items"]] == [
        item["claim_id"] for item in full["canonical_notes_and_claims"]["items"]
    ]
    assert recovered["budget"]["states"] == {
        "passages": "not-requested", "observations": "not-requested",
        "claims": "delivered", "concepts": "not-requested",
    }
    floor = first[0]
    assert floor["budget"]["overflow"] is True
    assert set(floor["budget"]["states"].values()) == {"omitted"}
    assert "--include CATEGORY" in floor["budget"]["recovery_note"]
    assert floor["next_commands"] == list(floor["budget"]["recovery"].values())
    assert first[2]["budget"]["states"] == full["budget"]["states"]
    assert first[2]["budget"]["recovery"] == {}


def test_budget_states_name_empty_unavailable_and_not_requested(indexed_world):
    world = indexed_world
    fresh = _direct(world, include=["observations"])
    validate_contract(ROOT, "research-context-v2.schema.json", fresh)
    assert fresh["budget"]["states"] == {
        "passages": "not-requested", "observations": "unavailable",
        "claims": "not-requested", "concepts": "not-requested",
    }
    assert fresh["budget"]["recovery"] == {} and fresh["budget"]["omitted"]["observations"] == 0
    _capture(world)
    empty = _direct(world, query="zzzzqqq")
    validate_contract(ROOT, "research-context.schema.json", empty)
    assert empty["budget"]["states"] == {
        "passages": "empty", "observations": "empty", "claims": "empty", "concepts": "empty",
    }
    assert empty["budget"]["recovery"] == {} and set(empty["budget"]["omitted"].values()) == {0}
    index_files = list((world / "generated/material-search").glob("*.sqlite3"))
    assert index_files
    for item in index_files:
        item.unlink()
    broken = _direct(world, include=["passages"])
    validate_contract(ROOT, "research-context-v2.schema.json", broken)
    assert broken["primary_material_passages"]["status"] == "unavailable"
    assert broken["budget"]["states"]["passages"] == "unavailable"
    assert broken["budget"]["recovery"] == {} and broken["budget"]["omitted"]["passages"] == 0
    assert broken["budget"]["used_bytes"] == len(canonical_json_bytes(broken)) <= 6000


def test_recovery_commands_preserve_request_scope_and_execute(indexed_world):
    world = indexed_world
    authorized = _add_claim(world, "delegated", [WS_DELEGATED])
    _capture(world)
    flags = ("--workspace", WS_DELEGATED, "--source", SRC, "--unit", "unit-demo-l01",
             "--concept", CONCEPT, "--mode", "lexical")
    answer = _read(world, *flags, "--budget-chars", "1000")
    assert answer["budget"]["overflow"] is True
    assert answer["budget"]["states"]["claims"] == "omitted"
    from learning_os.app.handlers.research_context import _parse_request, _recovery_command

    request = _parse_request({"query": QUERY, "source": SRC, "unit": "unit-demo-l01",
                              "workspace": WS_DELEGATED, "concept": CONCEPT, "mode": "lexical"})
    command = _recovery_command(request, "claims")
    assert shlex.split(command)[5:-2] == [
        f"--source={SRC}", "--unit=unit-demo-l01", f"--workspace={WS_DELEGATED}",
        f"--concept={CONCEPT}", "--mode=lexical"]
    recovered = _ok(_los(world, *shlex.split(command)))
    validate_contract(ROOT, "research-context-v2.schema.json", recovered)
    assert recovered["budget"]["states"]["claims"] == "delivered"
    [claim] = recovered["canonical_notes_and_claims"]["items"]
    assert claim["note_id"] == authorized and claim["contexts"] == [WS_DELEGATED]
    assert recovered["budget"]["used_bytes"] <= recovered["budget"]["limit_bytes"]


def test_qualified_budget_handles_oversized_units_and_recovers(indexed_world):
    world = indexed_world
    _add_claim(world, "giant", [], statement="Expected value " + "ä" * 1000, limitations="l" * 200)
    _add_claim(world, "small", [])
    _capture(world)
    full = _ok(_los(world, "research-context", QUERY, "--qualified", "--budget-chars", "20000", "--json"))
    validate_contract(ROOT, "research-context-v2.schema.json", full)
    assert full["budget"]["states"] == {
        "passages": "delivered", "observations": "delivered",
        "claims": "delivered", "concepts": "delivered",
    }
    assert [len(item["statement"]["text"].encode("utf-8"))
            for item in full["canonical_notes_and_claims"]["items"]] == [2015, 24]
    tight = _ok(_los(world, "research-context", QUERY, "--qualified", "--budget-chars", "6000", "--json"))
    validate_contract(ROOT, "research-context-v2.schema.json", tight)
    assert tight["budget"]["used_bytes"] == len(canonical_json_bytes(tight)) <= 6000
    assert tight["budget"]["states"]["passages"] == "omitted"
    assert tight["budget"]["states"]["claims"] == "partial"
    assert tight["budget"]["omitted"]["passages"] == 1
    kept = tight["canonical_notes_and_claims"]["items"]
    assert kept == full["canonical_notes_and_claims"]["items"][:len(kept)]
    assert all(item["statement"]["truncated"] == [] for item in kept)
    commands = tight["budget"]["recovery"]
    assert {"passages", "claims"} <= set(commands)
    recovered = _ok(_los(world, *shlex.split(commands["claims"])))
    validate_contract(ROOT, "research-context-v2.schema.json", recovered)
    assert recovered["budget"]["states"]["claims"] == "delivered"
    assert len(recovered["canonical_notes_and_claims"]["items"]) == 2


def test_budget_matrix_covers_every_category_combination(indexed_world):
    import itertools

    world = indexed_world
    for number in range(3):
        _add_claim(world, f"matrix-{number}", [])
    _capture(world)
    full = _direct(world, include=["passages,observations,claims,concepts"], budget_chars=20000)
    validate_contract(ROOT, "research-context-v2.schema.json", full)
    full_nodes = full["concept_neighbourhood"]["nodes"]
    assert full_nodes
    names = ("passages", "observations", "claims", "concepts")
    for size in range(1, 5):
        for combo in itertools.combinations(names, size):
            selected = ",".join(combo)
            for limit in (1000, 6000, 8000, 20000):
                answer = _direct(world, include=[selected], budget_chars=limit)
                validate_contract(ROOT, "research-context-v2.schema.json", answer)
                _assert_budget_accounting(answer, limit, full)
                concepts = answer["concept_neighbourhood"]
                if "concepts" in combo:
                    assert answer["budget"]["omitted"]["neighbourhood_nodes"] == (
                        len(full_nodes) - len(concepts.get("nodes", []))
                    )
                    state = answer["budget"]["states"]["concepts"]
                    assert (state == "delivered") == (answer["budget"]["omitted"]["neighbourhood_nodes"] == 0)
                    if state in ("partial", "omitted"):
                        assert "concepts" in answer["budget"]["recovery"] or "20000" in answer["budget"]["recovery_note"]
                    else:
                        assert "concepts" not in answer["budget"]["recovery"]
                else:
                    assert concepts == {"requested": False}
                    assert answer["budget"]["states"]["concepts"] == "not-requested"
            assert _direct(world, include=[selected], budget_chars=6000) == _direct(
                world, include=[selected], budget_chars=6000)


def test_concept_neighbourhood_edges_keep_the_stored_relation_evidence(indexed_world):
    world = indexed_world
    rel_path = world / "knowledge/concept-relations.yaml"
    doc = yaml.safe_load(rel_path.read_text(encoding="utf-8"))
    doc["relations"][0].update({
        "context": "Definition of variance uses the expectation",
        "source": "note-demo",
        "evidence": [{
            "source_id": SRC, "material_relpath": BOOK, "file_sha256": "a" * 64,
            "page": 1, "quote": "Expected value weights outcomes by probabilities.",
        }],
    })
    rel_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    answer = _direct(world, include=["concepts"])
    validate_contract(ROOT, "research-context-v2.schema.json", answer)
    [edge] = answer["concept_neighbourhood"]["edges"]
    assert edge["context"] == "Definition of variance uses the expectation"
    assert edge["source"] == "note-demo"
    assert edge["evidence"] == [{
        "source_id": SRC, "material": BOOK, "page": 1, "file_sha256": "a" * 64,
        "quote": "Expected value weights outcomes by probabilities.",
    }]


@pytest.mark.parametrize("reason", ["deprecated", "superseded", "practice"])
def test_ineligible_owner_cannot_retire_current_knowledge(world, reason):
    _write_note(world, "note-base", claims=[_nclaim("base", "Expected value")])
    meta = {"deprecated": {"state": "deprecated"}, "practice": {"role": "mock-exam"},
            "superseded": {}}[reason]
    _write_note(world, "note-old", claims=[_nclaim("old", "Expected value", supersedes_claim={
        "note_id": "note-base", "claim_id": "claim-base", "claim_sha256": _digest("base")})], **meta)
    if reason == "superseded":
        _write_note(world, "note-new", supersedes=["note-old"])
    bucket = _read(world)["canonical_notes_and_claims"]
    assert [row["claim_id"] for row in bucket["items"]] == ["claim-base"]
    assert bucket["historical_excluded"][reason + "_notes"] == 1
    assert bucket["historical_excluded"]["superseded_claims"] == 0


def test_distributed_terms_are_counted_once():
    from learning_os.app.handlers.research_context import _claim_match

    terms = {"limits", "finite", "variance"}
    hit = {"statement": "variance", "conditions": {"assumptions": ["finite variance"]}}
    score, fields = _claim_match(terms, hit, "limits")
    assert fields == ["statement", "title", "conditions"]
    assert score == .75
    assert score > _claim_match(terms, {"statement": "variance finite"}, "")[0]
    assert _claim_match(terms, {**hit, "limitations": "finite variance"}, "limits")[0] == score


def test_chain_and_independent_superseders_are_order_invariant(world):
    def replacement(slug, target):
        return _nclaim(slug, "Expected value", supersedes_claim={
            "note_id": "note-chain", "claim_id": "claim-" + target, "claim_sha256": _digest(target)})
    claims = [_nclaim("first", "Expected value"), replacement("second", "first"),
              replacement("third", "second"), replacement("other", "first")]
    for order in (claims, claims[::-1]):
        _write_note(world, "note-chain", claims=order)
        rows = _read(world)["canonical_notes_and_claims"]["items"]
        assert [(row["claim_id"], row["claim_sha256"]) for row in rows] == [
            ("claim-other", _digest("other")), ("claim-third", _digest("third"))]


def test_recovery_expands_once_then_stops_and_pinned_note_refuses_drift(world):
    for i in range(8):
        _add_claim(world, f"big-{i}", [], statement="Expected value " + "ä" * 950)
    query = """-expected 'value' "ä" expected value"""
    first = _direct(world, query=query, include=["claims"])
    command = first["budget"]["recovery"]["claims"]
    assert shlex.split(command)[-2:] == ["--", query]
    second = _ok(_los(world, *shlex.split(command)))
    assert second["query"] == query and second["snapshot_id"] == first["snapshot_id"]
    assert len(second["canonical_notes_and_claims"]["items"]) > len(first["canonical_notes_and_claims"]["items"])
    assert second["budget"]["states"]["claims"] == "partial"
    assert second["budget"]["recovery"] == {} and "ceiling" in second["budget"]["recovery_note"]
    assert second == _ok(_los(world, *shlex.split(command)))
    row = second["canonical_notes_and_claims"]["items"][0]
    [checked] = _ok(_los(world, *shlex.split(row["follow_up"]), "--json"))["claims"]
    assert checked["claim_sha256"] == row["claim_sha256"] and checked["lifecycle"] == "current"
    args = ["note-read", row["note_id"], "--expected-snapshot", second["snapshot_id"], "--json"]
    assert _los(world, *args).returncode == 0
    _add_claim(world, "later", [])
    assert _los(world, *args).returncode != 0


def test_allocator_skips_oversize_and_drops_optional_graph_and_guides():
    from learning_os.app.handlers.research_context import _apply_budget
    from learning_os.derive.concept_graph import neighbourhood

    graph = neighbourhood([{"from": "a", "to": f"b{i}", "type": "requires",
                            "context": "大" * 240} for i in range(16)], ["a"])
    items = [{"statement": "大" * size, "follow_up": "claim-check --note note-base",
              "inspect_required": True} for size in (2200, 100)]
    passages = [{"rank": 1, "snippet": "text"}]
    private = [{"statement": "readable"}]
    payload = {"canonical_notes_and_claims": {"items": items},
               "primary_material_passages": {"status": "ok", "items": passages},
               "private_research_observations": {"store_state": "recovery-required",
                                                 "store_available": True, "items": private}}
    _apply_budget(payload, passages, private, items, graph, 6000,
                  guide=[{"rank": 1, "alternatives": [{"text": "大" * 5000}], "omitted": 0}])
    assert payload["budget"]["used_bytes"] == len(canonical_json_bytes(payload)) <= 6000
    assert payload["canonical_notes_and_claims"]["items"] == items[1:]
    assert payload["primary_material_passages"]["items"] == passages
    assert payload["private_research_observations"]["items"] == private
    assert payload["budget"]["states"]["concepts"] == "partial"
    assert payload["next_commands"][0] == items[1]["follow_up"]


def test_single_category_small_exhaustive_feasibility():
    from itertools import product

    from learning_os.app.handlers.research_context import _apply_budget

    for limit in (1000, 6000, 8000, 20000):
        for sizes in ((3000, 50, 20), (9000, 8000, 7000), (200, 30, 50)):
            items = [{"text": "ö" * size} for size in sizes]
            payload = {"canonical_notes_and_claims": {"items": items}}
            _apply_budget(payload, [], [], items, None, limit, requested={"claims"})
            actual = payload["budget"]
            feasible = []
            for flags in product([False, True], repeat=3):
                selected = [item for item, keep in zip(items, flags, strict=True) if keep]
                trial = json.loads(json.dumps(payload))
                trial["canonical_notes_and_claims"]["items"] = selected
                trial["next_commands"] = []
                budget = trial["budget"]
                budget["overflow"] = False
                budget["omitted"]["claims"] = 3 - len(selected)
                budget["states"]["claims"] = "delivered" if all(flags) else "partial" if any(flags) else "omitted"
                if all(flags):
                    budget.pop("recovery_note", None)
                else:
                    budget["recovery_note"] = "Single-category byte ceiling reached. No further context expansion."
                for _ in range(3):
                    budget["used_bytes"] = len(canonical_json_bytes(trial))
                if budget["used_bytes"] <= limit:
                    feasible.append(selected)
            assert actual["overflow"] == (not feasible)
            assert bool(payload["canonical_notes_and_claims"]["items"]) == any(feasible)


def test_study_broker_allows_only_canonical_claim_forms_and_research_expansion(world, tmp_path, monkeypatch):
    from test_research_memory import SESSION_1

    from learning_os.adapters.study_broker import StudyBroker

    clock = tmp_path / "clock.json"
    clock.write_text(json.dumps({"now": NOW}), encoding="utf-8")
    monkeypatch.setenv("LOS_OBSERVATIONS", str(clock))
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    (world / "tools/los.py").symlink_to(ROOT / "tools/los.py")
    (world / "tools/learning_os").symlink_to(ROOT / "tools/learning_os", target_is_directory=True)
    note = _add_claim(world, "permitted", [WS_DELEGATED], limitations="finite support")
    for profile in ("study", "research", "keeper"):
        broker = StudyBroker(world, SESSION_1, scratch_dir=scratch, profile=profile)

        def ask(*args, broker=broker):
            return broker.handle_request({"tool": "los", "argv": list(args), "cwd": str(world)})

        try:
            if profile == "keeper":
                assert ask("research-context", QUERY, "--include", "claims").exit_code == 2
                assert ask("claim-check", "--note", note).exit_code == 2
                continue
            if profile == "study":
                for flags in ([], ["--include=observations"], ["--include", "claims,observations"],
                              ["--include=claims", "--include", "observations"]):
                    assert ask("research-context", QUERY, *flags).exit_code == 2
                for flags in (["--cards"], ["--draft", "../file"], ["--workspace", WS_DELEGATED],
                              ["--note", "../file"], ["--note", note, "--cards"]):
                    assert ask("claim-check", *flags).exit_code == 2
                result = ask("claim-check", "--note", note, "--json")
                assert result.exit_code == 0, result.stderr
                assert json.loads(result.stdout)["claims"][0]["limitations"] == "finite support"
            else:
                assert ask("research-context", QUERY, "--workspace", WS_OTHER).exit_code == 2
            result = ask("research-context", QUERY, "--include", "claims", "--budget-chars", "20000",
                         "--workspace", WS_DELEGATED)
            assert result.exit_code == 0, result.stderr
            answer = json.loads(result.stdout)
            assert answer["private_research_observations"] == {"requested": False, "items": []}
            assert answer["canonical_notes_and_claims"]["items"][0]["note_id"] == note
        finally:
            broker.close()


def test_real_typed_discovery_inspection_guidance_and_exact_normalized_page(indexed_world):
    from learning_os.adapters.obsidian_chat_gemini_read import ReadRefusal

    world = indexed_world
    (world / "tools/los.py").symlink_to(ROOT / "tools/los.py")
    nid = _add_claim(world, "typed", [], limitations="only finite support")
    endpoint = ReadEndpoint(world, "", "unit-demo-l01", "", has_research=False)

    def call(op, arg, **options):
        request = {"operation": op, "argument": arg, **options}
        result = endpoint.dispatch("tools/call", {"name": "los_read", "arguments": request})
        assert not result["isError"], result
        return json.loads(result["content"][0]["text"])

    assert call("note-read", nid, toc=True)["contract"] == "note-toc-v1"
    assert call("note-read", nid, query="expected value")["contract"] == "note-section-read-v1"
    assert call("search", "expected absentzzz", projection="agent")["representation"] == "guided-empty"
    answer = call("research-context", "finite support", include="claims", budget_chars=1000)
    assert answer["budget"]["omitted"]["claims"]
    more = call("research-context", "finite support", include="claims", budget_chars=20000,
                expected_snapshot=answer["snapshot_id"])
    [row] = more["canonical_notes_and_claims"]["items"]
    assert row["matched_in"] == ["limitations"]
    [verified] = call("claim-check", nid)["claims"]
    assert row["claim_sha256"] == verified["claim_sha256"]
    assert verified["limitations"] == "only finite support"
    assert call("dossier", "")["unit_id"] == "unit-demo-l01"
    assert call("related", "concept-expected-value")["items"]
    batch = call("material-search", QUERY, hypotheses=["probabilities"])
    assert [item["result"]["query"] for item in batch["items"]] == [QUERY, "probabilities"]
    data = call("material-search", QUERY, projection="agent", associate=True, alternatives=True)
    hit = data["hits"][0]
    source = data["sources"][hit["src"]]
    path = source["verified_material"]
    assert endpoint.digests[path] == source["sha256"]
    assert "Expected value" in str(call("material-span", path))
    (world.parent / "materials" / path).write_bytes(b"changed")
    for args in ({"operation": "material-span", "argument": path},
                 {"operation": "research-context", "argument": QUERY, "include": "observations"},
                 {"operation": "research-context", "argument": QUERY, "expected_snapshot": "stale"},
                 {"operation": "dossier", "argument": "unit-foreign"},
                 {"operation": "material-search", "argument": QUERY, "explore": "memory"},
                 {"operation": "claim-check", "argument": "seed-secret"},
                 {"operation": "resume", "projection": "agent"}):
        with pytest.raises(ReadRefusal):
            endpoint.read(args)
