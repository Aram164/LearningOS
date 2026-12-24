"""Generator tests: determinism, coverage, backlink inversion, reset scenario."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from stress_check import _generation_stress

from learning_os.derive.projection import generate_all, write_outputs
from learning_os.derive.projection.atlas import ATLAS_DOMAINS, DOMAIN_LABELS
from learning_os.derive.projection.outputs import _KEEP_TOP_DIRS
from learning_os.derive.projection.projection.stages import project_stages
from learning_os.domain.failures import TransactionFailure
from learning_os.store.loader import load_repo

TIMESTAMP_LINE = re.compile(r"^> Generated: .*$", re.MULTILINE)


def strip_timestamps(content: str, name: str) -> str:
    if name.endswith((".json", ".canvas")):
        data = json.loads(content)
        data.get("_generated", {}).pop("generated_at", None)
        if name == "manifest.identity.json":
            # A digest of the timestamped manifest bytes: it moves exactly
            # when they do (pinned separately below), so it is a timestamp
            # here.
            data.pop("manifest_sha256", None)
        return json.dumps(data, indent=2, sort_keys=True)
    return TIMESTAMP_LINE.sub("> Generated: X", content)


def test_generation_deterministic_except_timestamps(mini_repo):
    repo = load_repo(mini_repo)
    a = generate_all(repo, generated_at="T1")
    b = generate_all(load_repo(mini_repo), generated_at="T2")
    assert set(a) == set(b)
    for name in a:
        assert strip_timestamps(a[name], name) == strip_timestamps(b[name], name), name
    from learning_os.store.manifest_identity import bytes_sha256
    for run in (a, b):
        identity = json.loads(run["manifest.identity.json"])
        assert identity["manifest_sha256"] == bytes_sha256(
            run["manifest.json"].encode("utf-8"))


def test_generation_stress_tracks_the_declared_manifest_contract(mini_repo):
    """The atomic-read stress check must move with every manifest bump."""
    _digest, reads = _generation_stress(
        mini_repo, generations=2, readers=2, reads_per_reader=3)
    assert reads == 6


def test_generated_reset_rebuilds_everything(mini_repo):
    """Scenario 5 — delete generated/, rebuild: all outputs return, nothing canonical lost."""
    repo = load_repo(mini_repo)
    outputs = generate_all(repo, generated_at="T1")
    write_outputs(repo, outputs)
    gen = mini_repo / "generated"
    shutil.rmtree(gen)
    assert not gen.exists()
    repo2 = load_repo(mini_repo)
    outputs2 = generate_all(repo2, generated_at="T2")
    write_outputs(repo2, outputs2)
    for rel in outputs:
        assert (gen / rel).exists(), rel
    # canonical intact
    assert (mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md").exists()


def test_projection_rebuild_keeps_sibling_caches(mini_repo):
    """Sibling producers survive `make views`: text-cache, material-search,
    and dossiers are owned by their own tools, so stale-sweeping must leave
    them alone while still removing genuinely stale views."""
    repo = load_repo(mini_repo)
    gen = mini_repo / "generated"
    kept = gen / ".text-cache" / ("ab" * 32) / "pp-0001.txt"
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("cached page", encoding="utf-8")
    search = gen / "material-search" / "index.json"
    search.parent.mkdir(parents=True, exist_ok=True)
    search.write_text('{"_generated": {}}', encoding="utf-8")
    dossier = gen / "dossiers" / "unit-demo-l01-0123456789abcdef.json"
    dossier.parent.mkdir(parents=True, exist_ok=True)
    dossier.write_text('{"key": "context://unit-demo-l01/semantic-dossier@0123"}',
                       encoding="utf-8")
    stale = gen / "views-of-deleted-collection.md"
    stale.write_text("stale", encoding="utf-8")
    write_outputs(repo, generate_all(repo, generated_at="T1"))
    assert kept.read_text(encoding="utf-8") == "cached page"
    assert search.exists()
    assert dossier.exists()
    assert not stale.exists()
    assert "summaries" not in _KEEP_TOP_DIRS


def test_projection_rebuild_keeps_every_owned_cache_directory(mini_repo):
    gen = mini_repo / "generated"
    kept = []
    for name in sorted(_KEEP_TOP_DIRS):
        path = gen / name / "nested" / "cache.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
        kept.append((path, name))
    stale = gen / "stale.md"
    stale.write_text("stale", encoding="utf-8")

    write_outputs(load_repo(mini_repo), {"manifest.json": "new\n"})

    for path, name in kept:
        assert path.read_text(encoding="utf-8") == name
    assert not stale.exists()


def test_every_output_carries_generated_warning(mini_repo):
    repo = load_repo(mini_repo)
    outputs = generate_all(repo, generated_at="T1")
    for name, content in outputs.items():
        if name.endswith(".json"):
            assert "_generated" in json.loads(content), name
        else:
            assert "GENERATED" in content[:400], name


def test_manifest_covers_every_canonical_record(mini_repo):
    repo = load_repo(mini_repo)
    manifest = json.loads(generate_all(repo, generated_at="T1")["manifest.json"])
    ids = {r["id"] for r in manifest["records"]}
    for family in (repo.notes, repo.concepts, repo.sources, repo.modules, repo.workspaces):
        for rec_id in family:
            assert rec_id in ids, rec_id
    assert len(manifest["relations"]) == len(repo.relations)


def test_backlinks_equal_inverse_of_forward_references(mini_repo):
    repo = load_repo(mini_repo)
    backlinks = json.loads(generate_all(repo, generated_at="T1")["backlinks.json"])
    # independent recomputation of concept->notes from note frontmatter
    expected: dict[str, set] = {}
    for note in repo.notes.values():
        for cid in note.meta.get("concepts", []) or []:
            expected.setdefault(cid, set()).add(note.id)
    actual = {k: set(v) for k, v in backlinks["concept_to_notes"].items()}
    assert actual == expected
    expected_s: dict[str, set] = {}
    for note in repo.notes.values():
        for sid in note.meta.get("sources", []) or []:
            expected_s.setdefault(sid, set()).add(note.id)
    assert {k: set(v) for k, v in backlinks["source_to_notes"].items()} == expected_s
    # relation inversion
    for rel in repo.relations:
        out_edges = backlinks["concept_relations"][rel["from"]]["outgoing"]
        in_edges = backlinks["concept_relations"][rel["to"]]["incoming"]
        assert {"type": rel["type"], "to": rel["to"]} in out_edges
        assert {"type": rel["type"], "from": rel["from"]} in in_edges


def test_archived_workspace_excluded_from_indexes(mini_repo):
    arch = mini_repo / "archive" / "workspaces" / "2026" / "workspace-old-effort"
    arch.mkdir(parents=True)
    (arch / "CONTEXT.md").write_text(
        "---\nid: workspace-old-effort\ntype: workspace\ntitle: Old\n"
        "created: 2026-01-01\nstatus: complete\n---\n\n## Objective\n\nDone.\n"
        "\n## Current Scope\n\n-\n\n## Open Questions\n\n-\n\n## Next Action\n\n-\n",
        encoding="utf-8")
    repo = load_repo(mini_repo)
    outputs = generate_all(repo, generated_at="T1")
    assert "workspace-old-effort" not in outputs["concept-index.md"]
    assert "workspace-old-effort" not in outputs["source-index.md"]
    # but it is preserved in the manifest, marked archived
    manifest = json.loads(outputs["manifest.json"])
    rec = next(r for r in manifest["records"] if r["id"] == "workspace-old-effort")
    assert rec["archived"] is True


def test_generated_is_gitignored(repo_root):
    out = subprocess.run(["git", "check-ignore", "generated/manifest.json"],
                         cwd=repo_root, capture_output=True, text=True)
    assert out.returncode == 0, "generated/* must be gitignored"


@pytest.mark.full_repo
def test_real_repo_generates_and_selector_views_present(real_generated):
    outputs = real_generated
    src_index = outputs["source-index.md"]
    assert "## Selector view — per lecture" in src_index
    assert "## Selector view — per concept" in src_index
    coord = outputs["coordination-view.md"]
    assert "## Exam spine" in coord
    assert "## Active workspaces" in coord
    assert "## Neglect signals (Git)" in coord


def test_coordination_view_names_module_files_not_frozen_snapshot(mini_repo):
    # #114 item 7: the exam spine comes from each module's module.yaml.
    from learning_os.derive.projection.coordination import build_coordination_view

    view = build_coordination_view(load_repo(mini_repo), "test")
    header = next(line for line in view.splitlines()
                  if line.startswith("*Assembled from:"))
    assert "each module's module.yaml" in header
    assert "records/modules.yaml" not in header


def _t2_state(module, day, end):
    """The state the projector derives for a second-termin sitting.

    A recorded attempt settles it; otherwise it is unregistered while
    upcoming and unrecorded once elapsed. Mirrors the projector's own
    rule so these live-data tests stay correct after Aram records his
    registrations — the future #90 enables.
    """
    matching = [att for att in module.get("attempts", []) or []
                if att.get("termin") == 2 and str(att.get("date", "")) == end]
    for result in ("registered", "sat", "passed", "failed", "withdrawn"):
        if any(att.get("result") == result for att in matching):
            return result
    return "unregistered" if day <= end else "unrecorded"


@pytest.mark.full_repo
def test_real_manifest_reports_missing_records_and_drops_retired_rows(
        real_manifest, real_repo):
    manifest = real_manifest
    deadlines = manifest["academic_deadlines"]
    today = datetime.date.today().isoformat()
    exams = {(row.get("module_id"), row.get("start_date")): row.get("registration_state")
             for row in deadlines if row.get("kind") == "exam"}
    # A sitting with no recorded attempt is a visible missing record on
    # both sides of its date — never silently removed, never a false
    # "unregistered"-as-choice once elapsed.
    for module_id, end in (("module-hu-aml", "2026-09-30"),
                           ("module-hu-m2-statistik-analysis", "2026-10-09")):
        module = real_repo.modules[module_id]
        assert exams.get((module_id, end)) == _t2_state(module, today, end)
    # Past sittings with attempts stay visible as history.
    assert exams.get(("module-hu-aml", "2026-07-22")) == "withdrawn"
    assert exams.get(("module-hu-m2-statistik-analysis", "2026-07-27")) == "withdrawn"
    # Retired modules contribute no exam rows, open or otherwise.
    assert {(module_id, start) for (module_id, start) in exams
            if module_id in {"module-hu-algo2", "module-hu-amls"}} == set()
    for row in deadlines:
        for entry in row.get("modules", []) or []:
            assert entry["module_id"] not in {"module-hu-algo2", "module-hu-amls"}
    # The closed 2.-PZ window is gone; any surviving window must be open.
    assert not [row for row in deadlines
                if row.get("kind") == "registration-window"
                and row.get("label") == "2.-PZ Anmeldung"]
    for row in deadlines:
        if row.get("kind") == "registration-window":
            assert row["end_date"] >= today


@pytest.mark.full_repo
@pytest.mark.parametrize("day", [
    "2026-09-05", "2026-09-29", "2026-09-30", "2026-10-01",
    "2026-10-08", "2026-10-09", "2026-10-10",
])
def test_real_sitting_expiry_boundaries(real_repo, monkeypatch, day):
    from learning_os.derive.projection import modules_view

    # Freeze only this producer's clock; the loaded authored records are read
    # unchanged, and the shared generated-manifest fixture is never replaced.
    monkeypatch.setattr(
        modules_view, "observations",
        SimpleNamespace(today=lambda: datetime.date.fromisoformat(day)))
    deadlines = modules_view.academic_deadlines(real_repo)
    target = {"module-hu-aml": "2026-09-30",
              "module-hu-m2-statistik-analysis": "2026-10-09"}
    got = {row["module_id"]: row["registration_state"] for row in deadlines
           if row.get("kind") == "exam" and row.get("termin") == 2
           and row.get("module_id") in target}
    assert got == {module_id: _t2_state(real_repo.modules[module_id], day, end)
                   for module_id, end in target.items()}
    # Retired modules never contribute, on either side of a boundary.
    retired = {"module-hu-algo2", "module-hu-amls"}
    assert {row.get("module_id") for row in deadlines
            if row.get("module_id") in retired} == set()
    for row in deadlines:
        for entry in row.get("modules", []) or []:
            assert entry["module_id"] not in retired
    windows = [row for row in deadlines
               if row.get("kind") == "registration-window"
               and row.get("label") == "2.-PZ Anmeldung"]
    if day <= "2026-09-10":
        assert len(windows) == 1
        assert {entry["module_id"] for entry in windows[0]["modules"]} == {
            "module-hu-aml", "module-hu-m2-statistik-analysis"}
    else:
        assert windows == []


# ---------------------------------------------------------------- domain atlas


def test_domain_atlas_at_a_glance_covers_all_domains(mini_repo):
    """ADR-005: the atlas always maps ALL seven buckets + the excluded strata."""
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    atlas = outputs["domain-atlas.md"]
    assert "## At a glance" in atlas
    for dom in ("mathematics", "machine-learning", "systems", "data-systems",
                "algorithms", "programming", "cross-domain"):
        assert f"- **{dom}**" in atlas, dom
        assert f"## {dom}" in atlas, dom
    assert "- **mathematics** — 1 note" in atlas
    assert "External code repositories" in atlas
    assert "Stratum/" in atlas
    assert "Master's Planning" not in atlas
    assert "Legacy tree" not in atlas
    assert "## Not in this map" in atlas


def test_normal_atlas_generation_never_stats_legacy(mini_repo, monkeypatch):
    repo = load_repo(mini_repo)
    original_is_dir = Path.is_dir

    def guarded_is_dir(path: Path):
        if "legacy" in {part.casefold() for part in path.parts}:
            raise AssertionError(f"normal atlas touched sealed Legacy boundary: {path}")
        return original_is_dir(path)

    monkeypatch.setattr(Path, "is_dir", guarded_is_dir)
    atlas = generate_all(repo, generated_at="T1")["domain-atlas.md"]

    assert "Legacy tree" not in atlas


def test_domain_atlas_shelves_harvest_descriptions_and_never_drop(mini_repo):
    """Shelf descriptions are harvested from canonical collection fields; a
    collection missing from the view mapping falls back to cross-domain."""
    (mini_repo / "sources" / "collections" / "math-bookshelf.yaml").write_text(
        "title: Math shelf\ndescription: The demo shelf purpose line.\n"
        "entries:\n  - source: source-demo-book\n    why: demo\n",
        encoding="utf-8")
    (mini_repo / "sources" / "collections" / "future-shelf.yaml").write_text(
        "title: Future shelf\nentries:\n  - source: source-demo-book\n    why: x\n",
        encoding="utf-8")
    atlas = generate_all(load_repo(mini_repo), generated_at="T1")["domain-atlas.md"]
    math_section = atlas.split("## mathematics")[1].split("\n## ")[0]
    assert "[Math shelf](collections/math-bookshelf.md)" in math_section
    assert "The demo shelf purpose line." in math_section
    cross_section = atlas.split("## cross-domain")[1].split("\n## ")[0]
    assert "[Future shelf](collections/future-shelf.md)" in cross_section


def test_domain_atlas_enumerates_and_links_every_note(mini_repo):
    """A map that only counts its territory cannot be navigated. Every note is
    listed under its role with a working relative link and its id, so the atlas
    answers "what is in this domain" without a second lookup (ADR-005)."""
    atlas = generate_all(load_repo(mini_repo), generated_at="T1")["domain-atlas.md"]
    math_section = atlas.split("## mathematics")[1].split("\n## ")[0]
    assert "Notes by role:" in math_section
    note = next(iter(load_repo(mini_repo).notes.values()))
    rel = note.path.relative_to(mini_repo).as_posix()
    assert f"](../{rel})" in math_section, "note link must resolve from generated/"
    assert f"`{note.id}`" in math_section
    # The compact session-start block stays a census, not a listing.
    glance = atlas.split("## At a glance")[1].split("\n## ")[0]
    assert f"`{note.id}`" not in glance


def _nested_demo_note(mini_repo, bucket_dir: str, note_id: str) -> None:
    """A second note under knowledge/notes/<bucket>/, shaped like note-demo."""
    target = mini_repo / "knowledge" / "notes" / bucket_dir
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{note_id}.md").write_text(
        f"---\nid: {note_id}\ntype: note\ntitle: Nested note\n"
        "created: 2026-07-16\nrole: synthesis\n"
        "concepts: [concept-variance]\nsources: [source-demo-book]\n"
        "---\n\nBody prose.\n",
        encoding="utf-8")


def test_manifest_publishes_the_ordered_domain_catalog(mini_repo):
    """D5: the catalog publishes once — known domains first in ATLAS_DOMAINS
    order, unique ids, one-based order, labels resolved in Core."""
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    catalog = manifest["domains"]
    ids = [row["id"] for row in catalog]
    assert len(ids) == len(set(ids)), "catalog ids must be unique"
    assert ids[:len(ATLAS_DOMAINS)] == list(ATLAS_DOMAINS)
    assert [row["order"] for row in catalog] == list(range(1, len(catalog) + 1))
    for row in catalog:
        if row["id"] in DOMAIN_LABELS:
            assert row["label"] == DOMAIN_LABELS[row["id"]]


def test_manifest_domain_catalog_covers_every_published_reference(mini_repo):
    """Every note bucket and shelf domain is cataloged — and a note filed in a
    deeper subject folder is covered by its BUCKET, never by its subject name."""
    _nested_demo_note(mini_repo, "data-systems/narrow-topic", "note-nested")
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    ids = {row["id"] for row in manifest["domains"]}
    published = {row["domain_bucket"] for row in manifest["records"]
                 if row.get("type") == "note"}
    published |= {row["domain"] for row in manifest["records"]
                  if row.get("type") in {"collection", "topic-pack"}}
    assert published <= ids, "every referenced domain id is cataloged"
    assert "narrow-topic" not in ids, "a deeper subject folder is not a bucket"


def test_domain_catalog_keeps_empty_known_domains_and_labels_future_ones(mini_repo):
    """Empty known domains stay cataloged (a consumer seeding rows from the
    catalog never drops one), and a future bucket joins with a title-cased
    fallback label."""
    _nested_demo_note(mini_repo, "biophysics", "note-bio")
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    catalog = manifest["domains"]
    assert set(ATLAS_DOMAINS) <= {row["id"] for row in catalog}
    assert {"id": "biophysics", "label": "Biophysics",
            "order": len(ATLAS_DOMAINS) + 1} in catalog


def test_domain_glance_counts_notes_by_published_bucket(mini_repo):
    """_domain_glance consumes the published catalog + domain_bucket: a note
    under a deeper subject folder counts under its bucket, not its subject."""
    _nested_demo_note(mini_repo, "data-systems/narrow-topic", "note-nested")
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    from learning_os.app.handlers.reads import _domain_glance
    rows = {row["domain"]: row for row in _domain_glance(manifest)}
    assert "narrow-topic" not in rows
    assert rows["data-systems"]["notes"] == 1


def test_collection_records_carry_their_curation(mini_repo):
    """The shelf, not the registry, is where reading strategy lives: interfaces
    get the description, the domain and each entry's group/role from the
    manifest, and never re-parse the collection YAML (ADR-006)."""
    (mini_repo / "sources" / "collections" / "math-bookshelf.yaml").write_text(
        "title: Math shelf\ndescription: The demo shelf purpose line.\n"
        "entries:\n  - source: source-demo-book\n    group: tier-1-now\n"
        "    why: Read this first.\n",
        encoding="utf-8")
    manifest = json.loads(
        generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    shelf = next(row for row in manifest["records"]
                 if row["type"] == "collection" and row["id"] == "math-bookshelf")
    assert shelf["summary"] == "The demo shelf purpose line."
    assert shelf["domain"] == "mathematics"
    assert shelf["entries"] == [{"source": "source-demo-book", "group": "tier-1-now",
                                 "why": "Read this first."}]
    assert shelf["sources"] == ["source-demo-book"]


def test_health_reports_wiring_debt(mini_repo):
    """ADR-005 (3C): visibility debt is measured in the health report — a source
    with no concept-linked evaluation, no shelf, and no note reference is
    'least visible'; wired sources are counted, never listed as debt."""
    import yaml as _yaml
    src_file = mini_repo / "sources" / "sources.yaml"
    data = _yaml.safe_load(src_file.read_text(encoding="utf-8"))
    data["sources"].append({"id": "source-unwired", "title": "Unwired Thing",
                            "type": "book"})
    src_file.write_text(_yaml.safe_dump(data), encoding="utf-8")
    health = generate_all(load_repo(mini_repo), generated_at="T1")["reports/health.md"]
    assert "## Source wiring (visibility debt)" in health
    assert "concept-wired" in health and "1/2" in health
    assert "**least visible**" in health and "`source-unwired`" in health
    assert "Wire on use" in health


def test_health_flags_shelves_missing_an_explicit_atlas_domain(mini_repo):
    """Review 2026-09-09: a collection the shelf→domain map does not name
    renders as cross-domain. The health report names it so the fallback
    never fires silently; explicitly mapped shelves stay out of the signal."""
    import yaml as _yaml
    coll = mini_repo / "sources" / "collections"
    (coll / "shelf-unmapped.yaml").write_text(
        _yaml.safe_dump({"title": "Unmapped shelf", "entries": []}),
        encoding="utf-8")
    (coll / "math-bookshelf.yaml").write_text(
        _yaml.safe_dump({"title": "Mapped shelf", "entries": []}),
        encoding="utf-8")
    (coll / "exam-practice-banks.yaml").write_text(
        _yaml.safe_dump({"title": "Mixed exam banks", "entries": []}),
        encoding="utf-8")
    health = generate_all(load_repo(mini_repo), generated_at="T1")["reports/health.md"]
    assert "## Atlas shelf placement" in health
    assert "`shelf-unmapped`" in health
    assert "`math-bookshelf`" not in health
    assert "`exam-practice-banks`" not in health



@pytest.mark.parametrize("failure", ["revision", "status", "revision-timeout", "status-timeout", "missing-git"])
def test_git_failure_does_not_publish_manifest(mini_repo, monkeypatch, failure):
    (mini_repo / ".git").mkdir(exist_ok=True)
    from learning_os.domain.failures import TransactionFailure

    repo = load_repo(mini_repo)
    manifest_path = mini_repo / "generated/manifest.json"
    manifest_path.write_text("previous manifest", encoding="utf-8")
    real_run = subprocess.run

    def run(args, **kwargs):
        if args[:2] not in (["git", "rev-parse"], ["git", "status"]):
            return real_run(args, **kwargs)
        query = "revision" if args[1] == "rev-parse" else "status"
        if failure == "missing-git":
            raise FileNotFoundError("git unavailable")
        if failure == query + "-timeout":
            raise subprocess.TimeoutExpired(args, 30)
        if failure == query:
            return subprocess.CompletedProcess(args, 128, stdout="", stderr="fatal: unable to read index")
        return subprocess.CompletedProcess(args, 0, stdout="deadbeef" if query == "revision" else "", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    message = "timed out" if "timeout" in failure else "unavailable" if failure == "missing-git" else "unable to read index"
    with pytest.raises(TransactionFailure, match=message):
        write_outputs(repo, generate_all(repo, generated_at="T1"))
    assert manifest_path.read_text(encoding="utf-8") == "previous manifest"


def test_non_git_tree_generates_with_null_revision(mini_repo, monkeypatch):
    # Stop Git discovery before the containing checkout; do not mock Git's answer.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(mini_repo.parent))
    repo = load_repo(mini_repo)
    outputs = generate_all(repo)
    write_outputs(repo, outputs)
    manifest = json.loads((mini_repo / "generated/manifest.json").read_text())
    assert manifest["_generated"]["source_revision"] is None
    assert manifest["_generated"]["source_dirty"] is False


@pytest.mark.parametrize("status, dirty", [("", False), (" M knowledge/concepts.yaml\n", True)])
def test_successful_git_queries_publish_answer(tmp_path, monkeypatch, status, dirty):
    (tmp_path / ".git").mkdir(exist_ok=True)
    from learning_os.derive.projection.common import git_state as _git_state

    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0,
            stdout="deadbeef" if args[1] == "rev-parse" else status, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    assert _git_state(tmp_path) == ("deadbeef", dirty)


def test_git_state_reads_without_refreshing_index_or_leaving_lock(tmp_path):
    """A stat-only change stays clean without a read-side Git index write."""
    from learning_os.derive.projection.common import git_state as _git_state

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"],
                   cwd=tmp_path, check=True)
    tracked = tmp_path / "knowledge" / "concepts.yaml"
    tracked.parent.mkdir()
    tracked.write_text("concepts: []\n", encoding="utf-8")
    subprocess.run(["git", "add", "knowledge/concepts.yaml"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=tmp_path, check=True)

    index = tmp_path / ".git" / "index"
    before = index.read_bytes()
    stamp = tracked.stat()
    os.utime(tracked, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))

    revision, dirty = _git_state(tmp_path)
    assert len(revision) == 40
    assert dirty is False
    assert index.read_bytes() == before
    assert not (tmp_path / ".git" / "index.lock").exists()


@pytest.mark.parametrize("marker", ["-", "*", "+", "1.", "12.", "1)", "12)"])
@pytest.mark.parametrize("continuation", ["  continuation", "continuation"])
@pytest.mark.parametrize("with_prose", [True, False])
def test_note_summary_prefers_prose_with_list_fallback(mini_repo, marker, continuation, with_prose):
    note = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    body = f"# Title\n\n---\n{marker} first item\n{continuation}\n{marker} second item\n\n* * *\n"
    if with_prose:
        body += "\nReal prose paragraph."
    note.write_text(note.read_text().replace("Body prose.", body), encoding="utf-8")
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    projected = next(row for row in manifest["records"] if row["id"] == "note-demo")
    expected = "Real prose paragraph." if with_prose else "first item continuation second item"
    assert projected["summary"] == expected


@pytest.mark.parametrize(("body", "expected"), [
    # A leading generator banner is not prose (#88).
    ("<!-- GENERATED file - do not edit; promoted by tools/material_summarize.py --promote -->\n"
     "# Title\n\nReal prose paragraph.",
     "Real prose paragraph."),
    # Multi-line comment blocks go the same way.
    ("<!--\nA long note to the next editor\nspanning lines.\n-->\n\nReal prose paragraph.",
     "Real prose paragraph."),
    # An inline comment leaves the surrounding prose joined.
    ("Motivation<!-- draft --> (p. 5): samples estimate means.",
     "Motivation (p. 5): samples estimate means."),
    # Adjacent comments each match.
    ("<!-- one --><!-- two -->\n\nReal prose paragraph.",
     "Real prose paragraph."),
    # A note that is only a comment has an empty summary, never the comment.
    ("<!-- GENERATED file - do not edit -->\n", ""),
    ("<!--\nOnly a multi-line comment.\n-->", ""),
])
def test_note_summary_drops_html_comments(body, expected):
    from learning_os.derive.projection.common import first_para as _first_para
    from learning_os.derive.projection.common import strip_headings as _strip_headings

    assert _first_para(_strip_headings(body)) == expected


def test_promoted_banner_never_becomes_the_projected_summary(mini_repo):
    """End to end: the #88 banner shape projects the first prose paragraph."""
    note = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    banner = ("<!-- GENERATED file - do not edit; "
              "promoted by tools/material_summarize.py --promote -->\n")
    text = note.read_text(encoding="utf-8")
    assert "Body prose." in text
    note.write_text(text.replace("Body prose.", banner + "# Demo\n\nBody prose."),
                    encoding="utf-8")
    manifest = json.loads(generate_all(load_repo(mini_repo), generated_at="T1")["manifest.json"])
    projected = next(row for row in manifest["records"] if row["id"] == "note-demo")
    assert projected["summary"] == "Body prose."


def test_malformed_frontmatter_prevents_publication(mini_repo):
    from repo_builders import run_los

    # ensure it is generated first
    run_los(mini_repo, "generate")
    manifest_path = mini_repo / "generated" / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()

    note = next(iter(load_repo(mini_repo).notes.values()))
    original_text = note.path.read_text(encoding="utf-8")

    # break it
    broken_text = original_text.replace("id: ", "id: [broken", 1)
    note.path.write_text(broken_text, encoding="utf-8")

    # try generate
    broken_response = run_los(mini_repo, "generate")
    assert broken_response.returncode != 0
    # The refusal has to name the file the operator must go and repair; a count
    # of failures is not something anyone can act on.
    assert "cannot publish" in broken_response.stderr
    assert str(note.path.relative_to(mini_repo)) in broken_response.stderr

    # check that manifest is unchanged
    assert manifest_path.read_bytes() == manifest_bytes

    # repair it
    note.path.write_text(original_text, encoding="utf-8")
    repaired_response = run_los(mini_repo, "generate")
    assert repaired_response.returncode == 0

def test_unborn_head_generates_with_null_revision(mini_repo):
    subprocess.run(["git", "init"], cwd=mini_repo, check=True)
    repo = load_repo(mini_repo)
    outputs = generate_all(repo)
    write_outputs(repo, outputs)
    manifest = json.loads((mini_repo / "generated/manifest.json").read_text())
    # An unborn HEAD is empty history, not a failure: generation publishes with
    # no revision to name, and still reports the working tree honestly rather
    # than defaulting the flag (#10).
    assert manifest["_generated"]["source_revision"] is None
    assert manifest["_generated"]["source_dirty"] is True

def test_nested_export_boundaries(mini_repo):
    # mini_repo is an export inside the overall test runner repo
    repo = load_repo(mini_repo)
    outputs = generate_all(repo)
    write_outputs(repo, outputs)
    manifest = json.loads((mini_repo / "generated/manifest.json").read_text())
    assert manifest["_generated"]["source_revision"] is None

def test_boundary_functions_agree(mini_repo):
    from learning_os.derive.projection.common import git_state as _git_state
    from learning_os.derive.projection.common import stable_generated_at
    from learning_os.store.session.githistory import read_history
    rev, dirty = _git_state(mini_repo)
    assert rev is None
    
    assert stable_generated_at(mini_repo) == "(no Git history available)"
    assert read_history(mini_repo, "-1", "--format=%H") == ""

def test_failing_git_status_refuses(mini_repo):
    from learning_os.domain.failures import TransactionFailure
    subprocess.run(["git", "init"], cwd=mini_repo, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-m", "Initial"], cwd=mini_repo, check=True)
    
    index_file = mini_repo / ".git/index"
    index_file.write_bytes(b"corrupted_index_data")
    
    repo = load_repo(mini_repo)
    with pytest.raises(TransactionFailure, match="Git failed to check status|index file smaller than expected"):
        generate_all(repo)

def test_tools_generate_malformed_frontmatter_prevents_publication(mini_repo):
    import subprocess
    import sys

    generate_script = str(Path(__file__).parent.parent / "tools" / "generate.py")
    
    # ensure it is generated first
    subprocess.run([sys.executable, generate_script, "--root", str(mini_repo)],
                   cwd=str(mini_repo), check=True)
    manifest_path = mini_repo / "generated" / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()

    note = next(iter(load_repo(mini_repo).notes.values()))
    original_text = note.path.read_text(encoding="utf-8")

    # break it
    broken_text = original_text.replace("id: ", "id: [broken", 1)
    note.path.write_text(broken_text, encoding="utf-8")

    # try generate via tools/generate.py
    proc = subprocess.run([sys.executable, generate_script, "--root", str(mini_repo)],
                          cwd=str(mini_repo), capture_output=True, text=True)
    assert proc.returncode != 0
    assert "cannot publish" in proc.stdout or "cannot publish" in proc.stderr
    assert str(note.path.relative_to(mini_repo)) in proc.stdout or str(note.path.relative_to(mini_repo)) in proc.stderr
    
    # the existing manifest must not be overwritten
    assert manifest_path.read_bytes() == manifest_bytes


def test_structured_progress_stays_core_side_in_projection(mini_repo):
    """Stage progress is canonical-only: projecting it would change the
    published manifest shape, so it strips like knowledge_node_id."""
    repo = load_repo(mini_repo)
    data = {"stages": [{
        "id": "stage-demo", "title": "Demo", "status": "active",
        "resources": [],
        "progress": {"updated": "2026-09-26", "summary": "Worked §1.",
                      "next": "Again."},
    }]}
    [projected] = project_stages(repo, data)
    assert "progress" not in projected
    assert projected["status"] == "active"


def test_source_index_renders_one_useful_section_pair_as_one_line(mini_repo):
    """One single-pair entry projects one reading section — never two.

    Regression for the 2026-09-29 Grinstead shape complaint, where a
    schema-valid `{locator, use}` object rendered as two bogus sections.
    """
    import yaml

    from learning_os.derive.projection.sources import build_source_index

    path = mini_repo / "sources" / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["sources"][0]["evaluations"][0]["useful_sections"] = [
        {"§4.1, physical PDF pp. 141–149": "Discrete conditioning."}]
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    index = build_source_index(load_repo(mini_repo), generated_at="T1")
    assert index.count("  - section — ") == 1
    assert "§4.1, physical PDF pp. 141–149: Discrete conditioning." in index


def test_generate_rebuilds_through_an_empty_output_dir_and_refuses_a_full_one(mini_repo):
    repo = load_repo(mini_repo)
    write_outputs(repo, generate_all(repo, generated_at="T1"))
    manifest = mini_repo / "generated/manifest.json"
    manifest.unlink()
    manifest.mkdir()
    write_outputs(load_repo(mini_repo),
                  generate_all(load_repo(mini_repo), generated_at="T1"))
    assert manifest.is_file()
    manifest.unlink()
    manifest.mkdir()
    (manifest / "keep.txt").write_text("not ours", encoding="utf-8")
    with pytest.raises(TransactionFailure, match="non-empty directory"):
        write_outputs(load_repo(mini_repo),
                      generate_all(load_repo(mini_repo), generated_at="T1"))
    assert (manifest / "keep.txt").is_file()


def test_the_first_name_of_a_topic_stays_first_in_the_app_data(mini_repo):
    """The first alias is the name German books use; sorting would lose that."""
    path = mini_repo / "knowledge" / "concepts.yaml"
    text = path.read_text(encoding="utf-8")
    assert "aliases:" in text
    from learning_os.derive.projection.projection.records_knowledge import project_concepts
    repo = load_repo(mini_repo)
    cid = sorted(repo.concepts)[0]
    repo.concepts[cid]["aliases"] = ["Varianz", "Mean squared deviation"]
    [row] = [row for row in project_concepts(repo) if row["id"] == cid]
    assert row["aliases"] == ["Varianz", "Mean squared deviation"]
