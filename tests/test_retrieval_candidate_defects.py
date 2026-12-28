"""Known semantic divergences from the pinned candidate, using synthetic data.

Run with --runxfail for failing-before evidence. Remove the strict xfail in the
phase that repairs each defect. Other failures must surface in the normal run.
"""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from repo_builders import write_minimal_pdf
from retrieval_reference import (
    Approval,
    Assessment,
    Doc,
    Evidence,
    File,
    Generation,
    Route,
    Scope,
    Source,
    World,
    dossier_status,
    select_locations,
)

from learning_os.app.context import OpContext
from learning_os.app.handlers.materials import material_search
from learning_os.derive.search import t1_ranking
from learning_os.store.materials.search_index import open_index


class CandidateDivergence(AssertionError):
    """The candidate exhibited the exact documented defect."""


@pytest.mark.xfail(strict=True, raises=CandidateDivergence, reason="D1 stale build and hit path after rename")
def test_d1_warm_rename_matches_verified_location(tmp_path: Path):
    from test_memory_explore import _build_indexed_world
    from test_retrieval_lifecycle import _refresh_world

    root, _, _, _ = _build_indexed_world(tmp_path)
    old = root.parent / "materials" / "before.pdf"
    new = old.with_name("after.pdf")
    write_minimal_pdf(old, ["ZebraQuux distinctive synthetic text", "second page"])
    content_sha = sha256(old.read_bytes()).hexdigest()

    def observed_paths():
        ctx = OpContext(root=root, operation="material.search", channel="cli",
                        invocation="phase-0", gateway="test")
        response = material_search(ctx, {"query": "ZebraQuux", "json": True, "mode": "lexical"}).payload
        hit, = response["hits"]
        assert hit["sha256"] == content_sha and hit["page"] == 1
        reader = open_index(root)
        try:
            return reader.docs[content_sha].material, hit["material"]
        finally:
            reader.close()

    _refresh_world(root)
    assert observed_paths() == (old.name, old.name)
    old.rename(new)
    _refresh_world(root)
    assert not old.exists()
    assert sha256(new.read_bytes()).hexdigest() == content_sha
    authority = World("synthetic", locations=(File(f"materials/{new.name}", content_sha),),
                      generation=Generation("new", "same-text", "new-files"),
                      docs=(Doc(content_sha, f"materials/{old.name}", pages=2),))
    expected = Path(select_locations(authority)[content_sha].path).name
    actual = observed_paths()
    if actual == (old.name, old.name):
        raise CandidateDivergence(f"D1 index and lexical hit {actual!r}, expected {(expected,) * 2!r}")
    assert actual == (expected, expected)


@pytest.mark.parametrize("size", [4, 5])
@pytest.mark.xfail(strict=True, raises=CandidateDivergence, reason="D2 ranker contracts a whole approval")
def test_d2_missing_library_member_excludes_whole_dossier(tmp_path: Path, monkeypatch, size):
    files = tuple(File(f"materials/{i}.pdf", sha256(str(i).encode()).hexdigest()) for i in range(size))
    routes = tuple(Route(f"route-{i}", "unit-oracle", "module", f"source-{i}", (file,))
                   for i, file in enumerate(files))
    approval = Approval(
        "synthetic", "v1", "unit-oracle", tuple((r.id, r.token) for r in routes),
        tuple(Assessment(r.id, r.source, (Evidence(r.id, file),))
              for r, file in zip(routes, files, strict=True)),
    )
    authority = World(
        "synthetic", files, tuple(Source(r.source, frozenset({r.members[0].path})) for r in routes),
        routes, (approval,), generation=Generation("pages", "text", "files"),
        docs=tuple(Doc(file.sha, file.path) for file in files),
    )
    repo = SimpleNamespace(root=tmp_path, notes={}, concepts={}, unit_material_syntheses={
        approval.id: {
            "unit_id": approval.owner, "status": "approved",
            "route_assessments": [
                {"route_id": r.id, "source_id": r.source, "review_status": "deep-reviewed",
                 "evidence": [{"checksum": r.members[0].sha, "note": f"excerpt-{i}"}]}
                for i, r in enumerate(routes)
            ],
        },
    })
    # Hold the approval owner's freshness verdict fixed to isolate loss at
    # the ranker boundary. Source bytes and authorization are unchanged here.
    monkeypatch.setattr(t1_ranking, "current_unit_material_basis", lambda *a, **k: {})
    monkeypatch.setattr(t1_ranking, "material_synthesis_freshness", lambda *a, **k: {"status": "current"})
    # Supply fixed positive-control IDF. The synthetic population has a
    # single record and no FTS database to provide representative statistics.
    monkeypatch.setattr(t1_ranking.CorpusDF, "idf", lambda self, term: 2.0)
    seen = []
    original = t1_ranking.build_unified_records

    def capture(*args, **kwargs):
        canonical, private = original(*args, **kwargs)
        seen.append(canonical)
        return canonical, private

    monkeypatch.setattr(t1_ranking, "build_unified_records", capture)
    docs = {f.sha: (f.path, 1) for f in files}
    lost = min(docs)
    partial = {sha: doc for sha, doc in docs.items() if sha != lost}

    def run(scope, library):
        return t1_ranking.rank_records(repo, scope, "Approved Dossier synthetic", library=library,
                                       unit=approval.owner, scoped=True, hybrid=False, capture_pool=True)

    assert dossier_status(authority, approval) == "current"
    assert select_locations(authority, Scope(unit=approval.owner)).keys() == docs.keys()
    control = run(docs, docs)
    assert [row.id for row in control.leads] == ["dossier:synthetic"]
    scope_only = run(partial, docs)
    assert not scope_only.leads
    full, = seen[0]
    assert full.dossier_digests == frozenset(e.file.sha for e in approval.obligations)
    assert seen[1] == seen[0]

    reduced = replace(authority, docs=tuple(doc for doc in authority.docs if doc.sha != lost))
    assert dossier_status(reduced, approval) == "unavailable"
    outcome = run(partial, partial)
    if seen[2] and seen[2][0].dossier_digests == partial.keys():
        assert [row.id for row in outcome.leads] == ["dossier:synthetic"]
        assert seen[2][0].body != full.body
        raise CandidateDivergence(
            f"D2 approved {size}-member dossier ranked as {size - 1} members after library loss"
        )
    assert seen[2] == [] and not outcome.leads
