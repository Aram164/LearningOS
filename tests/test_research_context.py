"""Witness separate scoped reads and deterministic context budgeting."""

import json
import shlex
import shutil
from pathlib import Path

import build_material_search_index as builder
import material_text
import pytest
import yaml
from test_research_memory import (
    BOOK,
    NOW,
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
from learning_os.store.contracts.json_schema import validate_contract
from learning_os.store.materials.research_store import ResearchStore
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


def _add_claim(world: Path, slug: str, contexts: list[str], refs: list[dict] | None = None) -> str:
    note_id = f"note-context-{slug}"
    path = world / "knowledge/notes/mathematics" / f"{note_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": note_id,
        "type": "note",
        "title": f"Expected value {slug}",
        "contexts": contexts,
        "claims": [{"claim_id": f"claim-{slug}", "statement": f"Expected value in {slug}."}],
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
        "source_note_revision": 0, "claim_sha256": "0" * 64,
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
    assert claim["conflicts"][0]["referring_note_id"] == other
    assert claim["follow_up"] == f"claim-check --note {authorized}"
    assert answer["canonical_notes_and_claims"]["uncontexted_claim_notes"] == 1
    assert answer["concept_neighbourhood"]["seeds"] == [CONCEPT]
    passages = answer["primary_material_passages"]
    assert passages["scope"]["source_id"] == SRC
    best = passages["items"][0]
    assert best["material"] == BOOK and best["source_ids"] == [SRC]
    assert best["follow_up"] == (
        f'material-span --material "{BOOK}" --pages "pdf p. 1" --extract --layout --file-sha256 {best["sha256"]}'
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
    full = _read(indexed_world)
    flags = ("--budget-chars", "1300")
    trimmed = _read(indexed_world, *flags)
    assert trimmed == _read(indexed_world, *flags)
    assert trimmed["budget"]["used"] == len(canonical_json_bytes(trimmed)) <= 1300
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
