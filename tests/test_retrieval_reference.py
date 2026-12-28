"""Conformance from the ratified laws. Candidate probes live in a separate file."""
import os
import subprocess
import sys
from dataclasses import replace
from itertools import permutations, product
from pathlib import Path

import pytest
from retrieval_reference import (
    Answer,
    Approval,
    Assessment,
    Authorization,
    Doc,
    Evidence,
    File,
    Generation,
    Partition,
    Prepared,
    Proof,
    Record,
    Request,
    Route,
    Scope,
    Score,
    SemanticStep,
    Source,
    Strength,
    Subject,
    World,
    answer,
    batch,
    compose_generation,
    digest,
    dossier_status,
    final_disposition,
    population,
    proves,
    rank,
    renew,
    returnable,
    select_locations,
    statistics,
)

PUBLIC = Authorization(Partition("repo", "public", "public", False), "reader", "cli", 1)
STUDY = Authorization(Partition("repo", "store-1", "study", True), "reader", "broker", 1)
OTHER = replace(STUDY, partition=Partition("repo", "store-2", "research", True), actor="other")
A = File("materials/a.pdf", digest("a"))
B = File("materials/b.pdf", digest("b"))
C = File("other/c.pdf", digest("c"))
MOVED = replace(C, path="other/moved.pdf")
ALIAS = replace(A, path="other/a-alias.pdf")
DEEP = Route("r-deep", "unit", "module", "source", (A, B))
AUX = Route("r-aux", "unit", "module", "second", (C,))
CITATION = Evidence(DEEP.id, A)
COMPARISON = Evidence(DEEP.id, B, anchor="comparison")
APPROVAL = Approval(
    "dossier-1", "approved-v1", "unit", ((DEEP.id, DEEP.token), (AUX.id, AUX.token)),
    (Assessment(DEEP.id, DEEP.source, (CITATION, CITATION)),),
    comparisons=((CITATION, COMPARISON),),
)
CARD = Record("card-1", "v1", "needle private", ("concept",), Evidence(AUX.id, C), STUDY.partition)
NOTE = Record("note-1", "v1", "needle public", ("concept",))
G1 = Generation("pages-1", "text-1", "files-1")
G2 = replace(G1, instance="pages-2", inventory="files-2")
BASE = World("repo", (A, B, C), (Source("source", frozenset({A.path, B.path})),
                                Source("second", frozenset({C.path, MOVED.path}))),
             (DEEP, AUX), (), (NOTE,), (), (), G1, tuple(Doc(f.sha, f.path) for f in (A, B, C)))
READY = replace(BASE, approvals=(APPROVAL,), cards=(CARD,))
POSTINGS = (("needle", A.sha, 1, "lexical"), ("needle", C.sha, 1, "dense"),
            ("second", A.sha, 1, "lexical"), ("needle", C.sha, 1, "lexical"))
SCORES = {"note-1": Score(10, (.2, .4)), "card-1": Score(6, (.9,)),
          "dossier-1": Score(9, (.3,))}
LEXICAL = Request(mode="lexical")
WHOLE = Scope(unit="unit", source="source")


def members(world=READY, auth=STUDY):
    return {row.id: row for row in population(world, auth)}


def test_d1_current_path_precedence_and_page_projection():
    world = replace(READY, locations=(A, B, MOVED, ALIAS),
                    routes=(DEEP, replace(AUX, members=(MOVED,))))
    assert select_locations(world)[C.sha] == MOVED
    assert select_locations(world)[A.sha] == A
    assert select_locations(world, Scope(preferred=ALIAS.path))[A.sha] == ALIAS
    assert select_locations(world, Scope(material=A.path, preferred=ALIAS.path))[A.sha] == A
    assert select_locations(world, Scope(material=ALIAS.path, source="source")) == {}
    assert select_locations(world, Scope(paths=frozenset())) == {}
    replaced = replace(world, locations=(*world.locations, replace(C, sha=digest("replacement"))))
    assert select_locations(replaced)[C.sha] == MOVED
    assert select_locations(replaced, Scope(material=C.path)) == {}
    hit, = answer(replaced, PUBLIC, replace(LEXICAL, scope=Scope(material=MOVED.path)),
                  postings=POSTINGS).hits
    assert hit.handle == (C.sha, 1, MOVED.path)
    assert hit.bibliography == ("second",)
    assert hit.routes == ("r-aux",)
    multi_hit = answer(replaced, PUBLIC, LEXICAL, postings=POSTINGS).hits[0]
    assert multi_hit.routes == ()
    assert multi_hit.bibliography == ("source",)
    assert not answer(replace(world, locations=(A, B)), PUBLIC,
                      replace(LEXICAL, scope=Scope(material=MOVED.path)), postings=POSTINGS).hits


def test_d2_membership_scope_availability_and_freshness_have_different_effects():
    assert APPROVAL.obligations == (CITATION, CITATION, CITATION, COMPARISON)
    assert DEEP.token[0] == "aggregate" and AUX.token == ("file", C.sha)
    assert members()["dossier-1"].required == {A.sha, B.sha}

    partial = replace(WHOLE, paths=frozenset({A.path}))
    full = answer(READY, STUDY, replace(LEXICAL, scope=WHOLE), scores=SCORES)
    scoped = answer(READY, STUDY, replace(LEXICAL, scope=partial), scores=SCORES)
    assert "dossier-1" in full.leads and "dossier-1" not in scoped.leads
    assert (scoped.scores, scoped.population_stats) == (full.scores, full.population_stats)
    for scope in (Scope(module="module"), Scope(material=A.path),
                  replace(WHOLE, unit="bad"), replace(WHOLE, source="second")):
        assert "dossier-1" not in returnable(READY, scope, population(READY, STUDY))

    only_alias = replace(READY, sources=(Source("source", frozenset({ALIAS.path, B.path})),
                                        READY.sources[1]), locations=(*READY.locations, ALIAS))
    assert dossier_status(only_alias, APPROVAL) == "stale-basis"
    alias_world = replace(READY, locations=(*READY.locations, ALIAS),
                          sources=(Source("source", frozenset({A.path, B.path, ALIAS.path})),
                                   READY.sources[1]))
    scope_via_alias = Scope(source="source", paths=frozenset({ALIAS.path, B.path}))
    assert select_locations(alias_world, scope_via_alias).keys() == {A.sha, B.sha}
    assert dossier_status(alias_world, APPROVAL) == "current"
    assert "dossier-1" not in returnable(alias_world, scope_via_alias, population(alias_world, STUDY))
    no_index = replace(READY, docs=tuple(d for d in READY.docs if d.sha != B.sha))
    assert dossier_status(no_index, APPROVAL) == "unavailable"
    absent = answer(no_index, STUDY, replace(LEXICAL, scope=WHOLE), scores=SCORES)
    assert "dossier-1" not in dict(absent.scores)
    assert no_index.approvals[0].obligations == APPROVAL.obligations
    assert dossier_status(replace(READY, locations=(A, B)), APPROVAL) == "stale-basis"
    assert dossier_status(READY, replace(APPROVAL, deep=())) == "malformed"
    assert dossier_status(READY, replace(APPROVAL, basis=((DEEP.id, ("file", A.sha)),
                                                        (AUX.id, AUX.token)))) == "stale-basis"
    forged = replace(COMPARISON, file=File(A.path, B.sha))
    assert dossier_status(READY, replace(APPROVAL, absence_bounds=(forged,))) == "unresolved"

    # A missing non-cited member of a verified aggregate still stales its basis.
    appendix = File("materials/appendix.md", digest("appendix"))
    aggregate = replace(DEEP, members=(A, B, appendix))
    doc = replace(APPROVAL, basis=((DEEP.id, aggregate.token), (AUX.id, AUX.token)))
    with_appendix = replace(READY, routes=(aggregate, AUX), locations=(*READY.locations, appendix),
                            sources=(replace(READY.sources[0], paths=frozenset({
                                A.path, B.path, appendix.path})), READY.sources[1]))
    assert dossier_status(with_appendix, doc) == "current"
    assert dossier_status(replace(with_appendix, locations=READY.locations), doc) == "stale-basis"

    ref = replace(APPROVAL, analysis_refs=((NOTE.id, NOTE.revision, CITATION),))
    referenced = replace(READY, notes=(replace(NOTE, evidence=CITATION),))
    assert dossier_status(referenced, ref) == "current"
    assert dossier_status(replace(referenced, notes=(NOTE,)), ref) == "stale-reference"


def test_public_population_and_normalization_ignore_private_competitors():
    hidden = replace(CARD, id="other-card", private=OTHER.partition)
    before = answer(READY, PUBLIC, Request(), scores=SCORES)
    changed = replace(READY, cards=(replace(CARD, text="needle " * 10, revision="v2"), hidden))
    scores = SCORES | {"other-card": Score(100, (1.0,))}
    assert answer(changed, PUBLIC, Request(), scores=scores) == before
    assert answer(replace(changed, cards_available=False), PUBLIC, Request(), scores=scores) == before
    assert set(members(changed, STUDY)) == {"note-1", "dossier-1", "card-1"}
    assert set(members(changed, OTHER)) == {"note-1", "dossier-1", "other-card"}
    other_profile = replace(STUDY, partition=replace(STUDY.partition, profile="research"))
    assert set(members(changed, other_profile)) == {"note-1", "dossier-1"}
    assert answer(READY, replace(PUBLIC, allowed=False), LEXICAL).error == "refused"
    wrong_root = replace(STUDY, partition=replace(STUDY.partition, repository="elsewhere"))
    assert answer(READY, wrong_root, LEXICAL).error == "refused"


def test_l4_channels_select_after_eligibility_and_semantic_has_independent_candidate():
    notes = tuple(Record(f"lex-{i}", "v1", "lexical") for i in range(7))
    notes += (NOTE,)
    rows = population(replace(BASE, notes=notes), PUBLIC)
    scores = {n.id: Score(99, (.1,)) for n in notes[:7]} | {NOTE.id: Score(0, (.2, .9))}
    raw, leads, _ = rank(rows, frozenset(n.id for n in notes), scores)
    assert leads == (NOTE.id,)
    assert dict(raw)[NOTE.id][2] == 1
    assert rank(rows, frozenset({notes[6].id}), scores, hybrid=False)[1] == (notes[6].id,)
    assert rank(rows, frozenset({notes[6].id}), scores)[0] == raw
    assert rank(rows, frozenset({notes[0].id, notes[1].id}), scores, hybrid=False)[1] == (
        notes[0].id, notes[1].id
    )
    private = tuple(replace(CARD, id=f"card-{i}") for i in range(8))
    cards = population(replace(BASE, cards=private), STUDY, memory=True)
    scores = {c.id: Score(80, (.9,)) for c in cards}
    _, kept, total = rank(cards, frozenset(scores), scores, memory=True, limit=2)
    assert kept == ("card-0", "card-1") and total == 8


@pytest.mark.parametrize("lookup,study,available", tuple(product((False, True), repeat=3)))
def test_l2_l5_l6_branch_execution(lookup, study, available):
    world = replace(READY, cards_available=available)
    auth = STUDY if study else PUBLIC
    work = []
    result = answer(world, auth, replace(LEXICAL, intent="lookup" if lookup else "discovery"),
                    postings=POSTINGS, scores=SCORES, work=work)
    assert result.hits == answer(world, auth, LEXICAL, postings=POSTINGS).hits
    expected = ["pages"]
    if not lookup:
        if study:
            expected.append("cards")
        expected.append("knowledge-ranking")
    assert work == expected
    assert result.pages_only is (True if lookup else None)
    if lookup:
        assert not result.leads and result.records_state == "omitted"
        assert result.disclosure == "Pages only. Knowledge and reading memory were not searched."
    elif study and not available:
        assert result.records_state == "unavailable"
    else:
        assert result.records_state == "completed"


def test_l6_empty_unavailable_degraded_and_omitted_remain_distinct():
    lookup = Request(intent="lookup")
    unavailable = answer(replace(READY, generation=None), PUBLIC, lookup)
    assert unavailable.pages_only is True and unavailable.page_state == "unavailable"
    assert unavailable.disclosure
    assert answer(READY, PUBLIC, lookup).page_state == "completed-empty"
    assert answer(READY, PUBLIC, lookup).records_state == "omitted"
    assert answer(READY, PUBLIC, Request()).records_state == "completed-empty"
    assert answer(READY, PUBLIC, Request(), record_dense_available=False).records_state == "degraded"
    memory = Request(intent="memory", mode="lexical")
    assert answer(BASE, STUDY, memory).records_state == "completed-empty"
    assert answer(replace(BASE, cards_available=False), STUDY, memory).error == "unavailable"
    assert answer(BASE, PUBLIC, memory).error == "refused"
    assert answer(READY, PUBLIC, LEXICAL, scores=SCORES).leads
    optional_work = []
    discovery = answer(READY, PUBLIC, replace(LEXICAL, optional=("associate", "alternatives")),
                       scores=SCORES, work=optional_work)
    assert discovery == answer(READY, PUBLIC, LEXICAL, scores=SCORES)
    assert optional_work == ["pages", "knowledge-ranking", "associate", "alternatives"]
    for incompatible in ("associate", "alternatives", "navigation", "memory"):
        work = []
        assert answer(READY, STUDY, replace(lookup, optional=(incompatible,)), work=work).error == "refused"
        assert work == []


def test_continuation_checks_intent_scope_and_generation_even_at_lookup_offset_zero():
    request = replace(LEXICAL, intent="lookup", limit=1)
    first = answer(READY, STUDY, request, postings=POSTINGS)
    next_page = replace(request, offset=1, guard=first.guard)
    assert answer(READY, STUDY, next_page, postings=POSTINGS).hits[0].sha == C.sha
    initial_discovery = answer(READY, STUDY, LEXICAL, postings=POSTINGS)
    discovery_next = replace(LEXICAL, offset=1, guard=initial_discovery.guard)
    assert answer(READY, STUDY, discovery_next, postings=POSTINGS).records_state == "inapplicable"
    revised = replace(READY, cards=(replace(CARD, revision="v2"),))
    assert answer(revised, STUDY, next_page, postings=POSTINGS) == answer(
        READY, STUDY, next_page, postings=POSTINGS)
    incompatible = (replace(next_page, intent="discovery"), replace(request, guard=digest("bad")),
                    replace(next_page, scope=Scope(source="source")), replace(next_page, guard=None))
    for candidate in incompatible:
        assert answer(READY, STUDY, candidate, postings=POSTINGS).error == "stale-snapshot"
    assert answer(replace(READY, generation=G2), STUDY, next_page, postings=POSTINGS).error == "stale-snapshot"
    assert answer(READY, replace(STUDY, allowed=False), next_page).error == "refused"


def test_i2_minimum_proof_compatibility_and_i3b_unique_renewals():
    subject = Subject(A, "inode-stamps-1", "no-symlinks", PUBLIC, G1.inventory)
    indexed = Proof(subject, Strength.INDEX_MATCH)
    assert proves(indexed, subject, Strength.INDEX_MATCH)
    assert not proves(indexed, subject, Strength.BYTE_DIGEST)
    assert not proves(indexed, subject, Strength.PINNED_BYTES)
    hashed = Proof(subject, Strength.BYTE_DIGEST)
    assert proves(hashed, subject, Strength.INDEX_MATCH)
    assert proves(hashed, subject, Strength.BYTE_DIGEST)
    assert not proves(hashed, subject, Strength.PINNED_BYTES)
    pinned = Proof(subject, Strength.PINNED_BYTES, buffer_live=True)
    assert proves(pinned, subject, Strength.PINNED_BYTES)
    assert not proves(replace(pinned, buffer_live=False), subject, Strength.PINNED_BYTES)
    for changed in (
        replace(subject, instance="inode-stamps-2"), replace(subject, boundary="internal-link"),
        replace(subject, authorization=STUDY), replace(subject, inventory=G2.inventory),
        replace(subject, authorization=replace(PUBLIC, epoch=2)), replace(subject, file=ALIAS),
    ):
        assert not proves(pinned, changed, Strength.INDEX_MATCH)
    contradictory = replace(subject, file=replace(A, sha=digest("replacement")))
    assert not proves(indexed, contradictory, Strength.INDEX_MATCH)
    selected, competitor, negative, pin = ("selected", "competitor", "absent", "page-pin")
    first = frozenset({selected, competitor, pin})
    second = frozenset({selected, negative, pin})
    assert renew(first | second, frozenset({selected, pin}), frozenset({selected})) == {
        selected, competitor, negative
    }


def test_i3_generation_compatibility_and_card_snapshot_capture():
    assert compose_generation(G1, G1) == "current"
    for other in (G2, replace(G1, instance="same-filename-replaced"),
                  replace(G1, policy="changed"), None):
        assert compose_generation(G1, other) == "stale-snapshot"
        assert batch(READY, STUDY, (LEXICAL,), semantic_steps=(SemanticStep(None, None),),
                     frequencies=other) == ("stale-snapshot", (), ())
    for guarded, attempt in product((False, True), (0, 1)):
        request = replace(LEXICAL, guard="guard") if guarded else LEXICAL
        expected = "stale-snapshot" if guarded or attempt else "retry"
        assert final_disposition(shared_current=False, guarded=guarded, attempt=attempt) == expected
        assert batch(READY, STUDY, (request,), semantic_steps=(SemanticStep(None, None),),
                     frequencies=G1, shared_current=False, attempt=attempt) == (expected, (), ())
    pinned = READY
    changed = replace(pinned, generation=G2, cards=(replace(CARD, revision="v2"),))
    assert compose_generation(pinned.generation, G1) == "current"
    assert members(pinned)[CARD.id].revision == "v1"
    assert members(changed)[CARD.id].revision == "v2"


@pytest.mark.parametrize("event", ["initial-missing", "replaced", "removed", "query-failure"])
def test_i3a_optional_pin_loss_and_failure_remain_local(event):
    old, new = "sem-1", "sem-2"
    cases = {
        "initial-missing": ((None, old, new), (None, new, new), (False,) * 3,
                            ("missing", "missing", "missing")),
        "replaced": ((old, new, new), (old, new, new), (False,) * 3,
                     ("current", "stale", "stale")),
        "removed": ((old, old, old), (old, None, old), (False,) * 3,
                    ("current", "stale", "stale")),
        "query-failure": ((old, old, old), (old, old, old), (False, True, False),
                          ("current", "encoder-failed", "current")),
    }
    pins, available, failures, statuses = cases[event]
    supplied = tuple(SemanticStep(*step) for step in zip(pins, available, failures, strict=True))
    request = Request(intent="lookup", mode="semantic")
    error, items, shared = batch(READY, PUBLIC, (request,) * 3, frequencies=G1,
                                 semantic_steps=supplied, postings=POSTINGS)
    assert error is None
    assert tuple(item.semantic_status for item in items) == statuses
    expected_steps = {
        "current": SemanticStep(old, old),
        "stale": SemanticStep(old, None),
        "missing": SemanticStep(None, None),
        "encoder-failed": SemanticStep(old, old, True),
    }
    assert items == tuple(answer(READY, PUBLIC, request, postings=POSTINGS,
                                 semantic=expected_steps[status]) for status in statuses)
    assert all(item.effective_mode == ("semantic" if status == "current" else "lexical-fallback")
               for item, status in zip(items, statuses, strict=True))
    assert dict(shared)[(C.sha, 1)] == (1, 2, 3)
    for item, status in zip(items, statuses, strict=True):
        assert tuple(hit.sha for hit in item.hits) == ((C.sha,) if status == "current" else (A.sha, C.sha))


def test_l7_order_duplicates_failures_shared_pages_and_views():
    queries = (LEXICAL, replace(LEXICAL, query="second"), replace(LEXICAL, query=" "),
               LEXICAL)
    for requests in sorted(set(permutations(queries)), key=repr):
        steps = (SemanticStep(None, None),) * len(requests)
        expected = tuple(answer(READY, STUDY, request, postings=POSTINGS, scores=SCORES)
                         for request in requests)
        error, items, shared = batch(READY, STUDY, requests, frequencies=G1, semantic_steps=steps,
                                     postings=POSTINGS, scores=SCORES)
        assert error is None and items == expected
        valid = tuple(i for i, request in enumerate(requests, 1) if request.query.strip())
        repeated = tuple(i for i, request in enumerate(requests, 1) if request.query == "needle")
        assert dict(shared) == {(A.sha, 1): valid, (C.sha, 1): repeated}
        assert items[repeated[0] - 1] == items[repeated[1] - 1]
        assert tuple(item.compact() for item in items) == tuple(item.compact() for item in expected)
        assert tuple(item.compact()[1] for item in items) == tuple(
            tuple(hit.handle for hit in item.hits) for item in items
        )


def test_mandatory_refinement_trace_every_prefix_warm_reopened_and_cache_off():
    # Rename keeps the single-file route token. This fixture explicitly retains
    # the current source declaration and changes its resolved route member.
    renamed = replace(BASE, locations=(A, B, MOVED), routes=(DEEP, replace(AUX, members=(MOVED,))))
    revised_card = replace(CARD, revision="v2", text="revised", evidence=Evidence(AUX.id, MOVED))
    added = replace(BASE, approvals=(), cards=())
    approval = replace(added, approvals=(APPROVAL,))
    ready = replace(approval, cards=(CARD,))
    rename = replace(ready, locations=renamed.locations, routes=renamed.routes)
    revised = replace(rename, cards=(revised_card,))
    republished = replace(revised, generation=G2)
    removed = replace(republished, locations=(A, MOVED))
    restored = replace(removed, locations=(A, B, MOVED))
    not_added = replace(BASE, locations=(), sources=(), routes=(), docs=())
    trace = (
        ("initial", not_added, {"note-1": "v1"}, (), None),
        ("add source", added, {"note-1": "v1"}, (A.path, C.path), None),
        ("approve dossier", approval, {"note-1": "v1", "dossier-1": "approved-v1"},
         (A.path, C.path), "current"),
        ("add card", ready, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v1"},
         (A.path, C.path), "current"),
        ("prepare", ready, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v1"},
         (A.path, C.path), "current"),
        ("rename", rename, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v1"},
         (A.path, MOVED.path), "current"),
        ("search", rename, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v1"},
         (A.path, MOVED.path), "current"),
        ("revise card", revised, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v2"},
         (A.path, MOVED.path), "current"),
        ("replace generation", republished, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v2"},
         (A.path, MOVED.path), "current"),
        ("remove evidence", removed, {"note-1": "v1", "card-1": "v2"}, (A.path, MOVED.path), "stale-basis"),
        ("restore", restored, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v2"},
         (A.path, MOVED.path), "current"),
        ("search", restored, {"note-1": "v1", "dossier-1": "approved-v1", "card-1": "v2"},
         (A.path, MOVED.path), "current"),
    )
    cache = Prepared()
    prior = None
    for step, world, expected, paths, status in trace:
        before = len(cache.rebuilt)
        options = dict(postings=POSTINGS, scores=SCORES)
        fresh = answer(world, STUDY, LEXICAL, **options)
        assert fresh == answer(world, STUDY, LEXICAL, prepared=cache, **options), step
        assert fresh == answer(world, STUDY, LEXICAL, prepared=Prepared(), **options), step
        assert {k: v.revision for k, v in members(world).items()} == expected, step
        assert tuple(hit.path for hit in fresh.hits) == paths, step
        assert (dossier_status(world, world.approvals[0]) if world.approvals else None) == status, step
        if prior == world:
            assert len(cache.rebuilt) == before, step
        prior = world


def test_maintenance_transitions_publication_and_authorization():
    cache = Prepared()
    assert cache.realize(READY, STUDY) == population(READY, STUDY)
    pending = cache.stage(READY, STUDY, "cards")
    old = cache.sections.copy()
    assert not cache.publish(pending, READY, STUDY, complete=False)
    assert cache.sections == old

    active = replace(CARD, id="card-2", revision="v2")
    replaced = replace(READY, cards=(replace(CARD, superseded_by=active.id), active))
    assert cache.realize(replaced, STUDY) == population(replaced, STUDY)
    assert not cache.publish(pending, replaced, STUDY)
    assert not cache.publish(pending, READY, STUDY)  # Parent was superseded.
    assert not cache.publish(pending, READY, OTHER)
    assert not cache.publish(pending, READY, replace(STUDY, allowed=False))

    changed_note = replace(NOTE, revision="v2", text="changed", superseded_by="note-2")
    new_note = replace(NOTE, id="note-2", revision="v1", text="new")
    states = (
        (replaced, {"note-1", "card-2", "dossier-1"}),
        (replace(replaced, cards=(active, active)), {"note-1", "dossier-1"}),
        (replace(replaced, cards=()), {"note-1", "dossier-1"}),
        (replace(READY, notes=(changed_note, new_note)), {"note-2", "card-1", "dossier-1"}),
        (replace(READY, notes=()), {"card-1", "dossier-1"}),
        (replace(READY, locations=(A, B, replace(C, sha=digest("new bytes")))),
         {"note-1"}),
        (replace(READY, locations=(*READY.locations, ALIAS)), {"note-1", "card-1", "dossier-1"}),
        (replace(READY, docs=tuple(d for d in READY.docs if d.sha != B.sha)), {"note-1", "card-1"}),
        (READY, {"note-1", "card-1", "dossier-1"}),
    )
    for world, expected in states:
        for auth in (STUDY, PUBLIC, OTHER):
            rows = cache.realize(world, auth)
            assert rows == population(world, auth)
            allowed = expected if auth == STUDY else expected - {"card-1", "card-2"}
            assert {row.id for row in rows} == allowed

    card_key = (STUDY.partition, "cards")
    for corrupt in (False, True):
        previous = cache.sections[card_key]
        if corrupt:
            cache.sections[card_key] = replace(previous, rows=())
        else:
            del cache.sections[card_key]
        before = len(cache.rebuilt)
        assert cache.realize(READY, STUDY) == population(READY, STUDY)
        assert cache.rebuilt[before:] == ["cards"]
    concept_added = replace(READY, concepts=(("concept", "Known"),))
    concept_renamed = replace(concept_added, concepts=(("concept", "New label"),))
    for world, label in ((READY, None), (concept_added, "Known"), (concept_renamed, "New label")):
        rows = cache.realize(world, STUDY)
        assert rows == population(world, STUDY)
        assert next(row for row in rows if row.id == "note-1").representation[1] == (("concept", label),)
    with pytest.raises(ValueError, match="refused"):
        cache.realize(READY, replace(STUDY, allowed=False))


def test_bounded_material_visibility_and_auth_pairs():
    # Independent visibility toggles, including an alias that can keep bytes
    # in the library but cannot rebind the approved physical occurrence.
    for has_a, has_alias, has_b, index_b, study in product((False, True), repeat=5):
        live = tuple(f for f, present in ((A, has_a), (ALIAS, has_alias), (B, has_b), (C, True))
                     if present)
        world = replace(READY, locations=live, docs=tuple(d for d in READY.docs if d.sha != B.sha or index_b))
        auth = STUDY if study else PUBLIC
        expected = {"note-1"}
        if study:
            expected.add("card-1")
        if has_a and has_b and index_b:
            expected.add("dossier-1")
        assert set(members(world, auth)) == expected, (has_a, has_alias, has_b, index_b, study)
        assert (A.sha in select_locations(world)) == (has_a or has_alias)
        assert (A.sha in select_locations(world, Scope(source="source"))) == has_a


def test_negative_controls_are_detected_by_the_comparison_laws():
    # Deliberately bad observations presented to the same equality checks.
    correct = members()["dossier-1"]
    contracted = replace(correct, required=frozenset({A.sha}))
    assert contracted != correct
    scoped = replace(READY, docs=tuple(d for d in READY.docs if d.sha != B.sha))
    assert contracted.id not in members(scoped)
    visible = population(READY, PUBLIC)
    contaminated = population(READY, STUDY)
    assert statistics(contaminated) != statistics(visible)
    _, scoped_leads, _ = rank(visible, frozenset({"note-1"}), SCORES)
    clean, _, _ = rank(visible, frozenset({"note-1"}), SCORES)
    polluted, _, _ = rank(contaminated, frozenset({"note-1"}), SCORES)
    assert not scoped_leads
    assert dict(clean)["note-1"][1] == pytest.approx(.67449076)
    assert dict(polluted)["note-1"][1] == 0
    metadata = Proof(Subject(A, "same-stat", "no-symlinks", PUBLIC, G1.inventory), Strength.INDEX_MATCH)
    assert not proves(metadata, metadata.subject, Strength.BYTE_DIGEST)
    assert compose_generation(G1, replace(G1, instance=G2.instance)) == "stale-snapshot"
    assert Answer(records_state="completed-empty") != Answer(records_state="unavailable")


def test_shared_pages_use_full_digest_even_when_readable_handles_collide():
    first = replace(A, sha="a" * 12 + "0" * 52)
    second = replace(B, sha="a" * 12 + "1" * 52)
    world = replace(BASE, locations=(first, second),
                    docs=(Doc(first.sha, first.path), Doc(second.sha, second.path)))
    queries = (LEXICAL, replace(LEXICAL, query="second"))
    postings = (("needle", first.sha, 1, "lexical"), ("second", second.sha, 1, "lexical"))
    error, items, shared = batch(world, PUBLIC, queries, frequencies=G1,
                                 semantic_steps=(SemanticStep(None, None),) * 2, postings=postings)
    assert error is None and shared == ()
    assert [item.hits[0].sha for item in items] == [first.sha, second.sha]


def test_fresh_processes_produce_the_same_observation(monkeypatch):
    tests = str(Path(__file__).resolve().parent)
    monkeypatch.setenv("PYTHONPATH", tests)
    script = """
from retrieval_reference import answer, Prepared, stamp
from test_retrieval_reference import READY, STUDY, LEXICAL, POSTINGS, SCORES
cache = Prepared()
fixtures = dict(postings=POSTINGS, scores=SCORES)
fresh = answer(READY, STUDY, LEXICAL, **fixtures)
assert fresh == answer(READY, STUDY, LEXICAL, prepared=cache, **fixtures)
assert fresh == answer(READY, STUDY, LEXICAL, prepared=cache, **fixtures)
print(stamp(fresh))
"""
    results = [
        subprocess.check_output(
            [sys.executable, "-B", "-c", script],
            env=os.environ | {"PYTHONHASHSEED": str(seed)},
            text=True,
            timeout=10,
        ).strip()
        for seed in (1, 2)
    ]
    assert len(set(results)) == 1 and len(results[0]) == 64
