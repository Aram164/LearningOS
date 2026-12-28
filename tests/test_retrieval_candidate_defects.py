"""Production conformance against the synthetic retrieval oracle."""
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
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


def test_d1_warm_rename_matches_verified_location(tmp_path: Path, monkeypatch):
    import build_material_search_index
    import material_text
    from test_memory_explore import _build_indexed_world
    from test_retrieval_lifecycle import _refresh_world

    from learning_os.store.materials.retrieval_state import material_index_identity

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
    before_identity = material_index_identity(root)
    old.rename(new)
    with monkeypatch.context() as patch:
        def unexpected_extraction(*args, **kwargs):
            pytest.fail("A same-digest rename invoked page extraction")

        patch.setattr(material_text, "_extract", unexpected_extraction)
        patch.setattr(build_material_search_index, "pdf_layout_pages", unexpected_extraction)
        _refresh_world(root)
    after_identity = material_index_identity(root)
    assert before_identity["index_name"] == after_identity["index_name"]
    assert before_identity["index_fingerprint"] == after_identity["index_fingerprint"]
    assert before_identity["index_files_digest"] != after_identity["index_files_digest"]
    assert not old.exists()
    assert sha256(new.read_bytes()).hexdigest() == content_sha
    authority = World("synthetic", locations=(File(f"materials/{new.name}", content_sha),),
                      generation=Generation("new", "same-text", "new-files"),
                      docs=(Doc(content_sha, f"materials/{old.name}", pages=2),))
    expected = Path(select_locations(authority)[content_sha].path).name
    actual = observed_paths()
    assert actual == (expected, expected)


@pytest.mark.parametrize(("multifile", "qualified_alias"), [
    (False, False), (True, False), (False, True),
], ids=["single-file", "multi-file", "registered-alias"])
def test_d2_missing_library_member_excludes_whole_dossier(
    mini_repo, multifile, qualified_alias, monkeypatch,
):
    from repo_builders import _sliced_route, _sliced_unit, _valid_dossier

    from learning_os.derive.material_synthesis import (
        material_synthesis_freshness,
        synthesis_destination,
        validate_unit_material_synthesis,
    )
    from learning_os.store.loader import load_repo
    from learning_os.store.material_observations import LiveMaterialObservations

    first_name = "reviewed/lecture-01.pdf" if qualified_alias else "lecture-01.pdf"
    left = f"{first_name}; appendix.pdf" if multifile else first_name
    right = "lecture-02.pdf"
    owner = "unit-demo-l01"
    source = "source-demo-book"
    route_ids = ("route-demo-book", "route-demo-other")
    _sliced_unit(mini_repo, [_sliced_route(route_ids[0], left), _sliced_route(route_ids[1], right)])
    materials = mini_repo.parent / "materials" / source
    if qualified_alias:
        alias = materials / first_name
        alias.parent.mkdir()
        alias.symlink_to("../lecture-01.pdf")
    write_minimal_pdf(materials / right, ["Synthetic comparison response"])
    if multifile:
        write_minimal_pdf(materials / "appendix.pdf", ["Synthetic comparison-only witness"])
    dossier = _valid_dossier(mini_repo, route_ids[0], left)
    first, = dossier["route_assessments"]
    checksums = dossier["basis"]["material_checksums"]

    def citation(filename, route):
        return {"locator": f"{filename}, PDF p. 1 of 1", "checksum": checksums[route]}

    first["scope_of_absence"] = f"{first_name}, PDF p. 1 of 1"
    first["evidence"] = [citation(first_name, route_ids[0])]
    second = dict(first, route_id=route_ids[1], locator=right,
                  scope_of_absence=f"{right}, PDF p. 1 of 1",
                  evidence=[citation(right, route_ids[1])])
    dossier["route_assessments"].append(second)
    compared = "appendix.pdf" if multifile else "lecture-01.pdf"
    dossier["comparisons"] = [{
        "left_route_id": route_ids[0], "right_route_id": route_ids[1],
        "relation": "complements", "narrative": "The examples develop different aspects.",
        "concept_ids": first["concept_ids"],
        "evidence": {"left": [citation("appendix.pdf" if multifile else first_name, route_ids[0])],
                     "right": [citation(right, route_ids[1])]},
    }]

    assert validate_unit_material_synthesis(mini_repo, owner, dossier) is dossier
    destination = synthesis_destination(mini_repo, owner)
    destination.write_text(yaml.safe_dump(dossier), encoding="utf-8")
    repo = load_repo(mini_repo)
    assert material_synthesis_freshness(mini_repo, owner, dossier, repo=repo)["status"] == "current"

    files = {f.name: File(f"materials/{source}/{f.name}", sha256(f.read_bytes()).hexdigest())
             for f in sorted(materials.glob("*.pdf"))}
    first_files = ((files["lecture-01.pdf"], files["appendix.pdf"]) if multifile
                   else (files["lecture-01.pdf"],))
    routes = (Route(route_ids[0], owner, "module-demo", source, first_files),
              Route(route_ids[1], owner, "module-demo", source, (files[right],)))
    approval = Approval(dossier["id"], "v1", owner, tuple((r.id, r.token) for r in routes), (
        Assessment(routes[0].id, source, (Evidence(routes[0].id, files["lecture-01.pdf"]),)),
        Assessment(routes[1].id, source, (Evidence(routes[1].id, files[right]),)),
    ), comparisons=((Evidence(routes[0].id, files[compared]), Evidence(routes[1].id, files[right])),))
    all_files = tuple(files.values())
    world = World("synthetic", all_files, (Source(source, frozenset(f.path for f in all_files)),),
                  routes, (approval,), generation=Generation("pages", "text", "files"),
                  docs=tuple(Doc(f.sha, f.path) for f in all_files))
    docs = {f.sha: (f.path.removeprefix("materials/"), 1) for f in all_files}
    expected = frozenset(e.file.sha for e in approval.obligations)

    def dossier_records(library):
        return [r for r in t1_ranking.build_canonical_records(repo, library)
                if r.origin == "approved_dossier"]

    assert dossier_status(world, approval) == "current"
    assert select_locations(world, Scope(unit=owner)).keys() == docs.keys()
    complete = dossier_records(docs)

    missing_sha = files[compared].sha
    partial = {sha: doc for sha, doc in docs.items() if sha != missing_sha}
    reduced = replace(world, docs=tuple(d for d in world.docs if d.sha != missing_sha))
    assert dossier_status(reduced, approval) == "unavailable"
    assert not dossier_records(partial)
    assert len(complete) == 1
    assert complete[0].dossier_digests == expected

    # Deterministic lexical evidence gives the complete control an admitted lead.
    monkeypatch.setattr(t1_ranking.CorpusDF, "idf", lambda self, term: 2.0)
    seen = []
    build = t1_ranking.build_unified_records

    def observe_population(*args, **kwargs):
        canonical, private = build(*args, **kwargs)
        seen.append(canonical)
        return canonical, private

    monkeypatch.setattr(t1_ranking, "build_unified_records", observe_population)
    for scope, paths in ((docs, set(complete[0].dossier_paths)), (partial, None),
                         (docs, {"unrelated/alias.pdf"})):
        ranked = t1_ranking.rank_records(
            repo, scope, "Approved Dossier", library=docs, unit=owner, scoped=True, hybrid=False,
            scope_paths=paths, capture_pool=True,
        )
        eligible = scope == docs and paths == complete[0].dossier_paths
        assert (complete[0].id in {r.id for r in ranked.leads}) == eligible
        assert bool(ranked.pool and complete[0].id in ranked.pool.by_id) == eligible
    assert all(rows == seen[0] for rows in seen)
    assert destination.is_file()
    if qualified_alias:
        observations = LiveMaterialObservations(mini_repo)
        observed_records = t1_ranking.build_canonical_records(repo, docs, observations=observations)
        assert any(row.origin == "approved_dossier" for row in observed_records)
        assert observations.validate()
        alias.unlink()
        alias.symlink_to("../lecture-02.pdf")
        assert not observations.validate()


def test_d1_old_index_uses_verified_alias_after_replacement(tmp_path):
    from test_memory_explore import _build_indexed_world
    from test_retrieval_lifecycle import _refresh_world

    root, _, _, _ = _build_indexed_world(tmp_path)
    materials = root.parent / "materials"
    original = materials / "a-original.pdf"
    alias = materials / "z-surviving.pdf"
    write_minimal_pdf(original, ["ZebraQuux distinctive synthetic text"])
    contents = original.read_bytes()
    alias.write_bytes(contents)
    _refresh_world(root)
    sha = sha256(contents).hexdigest()
    write_minimal_pdf(original, ["Different bytes at the former preferred path"])
    authority = World(
        "synthetic", locations=(File(f"materials/{original.name}", sha256(original.read_bytes()).hexdigest()),
                                File(f"materials/{alias.name}", sha)),
        generation=Generation("pages", "text", "files"),
        docs=(Doc(sha, f"materials/{original.name}"),),
    )
    ctx = OpContext(root=root, operation="material.search", channel="cli",
                    invocation="phase-1", gateway="test")
    hit, = material_search(ctx, {"query": "ZebraQuux", "json": True, "mode": "lexical"}).payload["hits"]
    expected = Path(select_locations(authority)[sha].path).name
    assert (hit["sha256"], hit["material"], hit["material_reference"]["material"]) == (sha, expected, expected)
