"""Validator unit tests against the synthetic minimal repo + the real repository."""

from __future__ import annotations

import textwrap

import pytest
import yaml

from learning_os.derive.validation import validate
from learning_os.derive.validation.references import classify_markdown_link, parse_reference_uri
from learning_os.store.loader import load_repo


def codes(issues, severity=None):
    return [i.code for i in issues if severity is None or i.severity == severity]


def run(root):
    return validate(load_repo(root))


def _module_data(mini_repo):
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    path = mini_repo / "curriculum" / "modules" / "module-demo" / "module.yaml"
    return path, yaml.safe_load(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- clean base
def test_mini_repo_is_clean(mini_repo):
    issues = run(mini_repo)
    assert codes(issues, "E") == [], [str(i) for i in issues]


_SHAPE_CASES = [
    # (file, field, malformed value): each crashed validate with a raw
    # TypeError/AttributeError naming no file before Validator.run contained
    # crashes on schema-invalid input.
    ("curriculum/modules/module-demo/module.yaml", "unit_order", [{"id": "unit-demo-l01"}]),
    ("curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml", "stages", "not-a-list"),
    ("work/active/workspace-demo/CONTEXT.md", "unit_ids", [{"id": "unit-demo-l01"}]),
    ("knowledge/notes/mathematics/note-demo.md", "concepts", [{"id": "concept-variance"}]),
]


@pytest.mark.parametrize(("rel", "field", "malformed"), _SHAPE_CASES)
def test_schema_invalid_record_is_a_named_error_not_a_crash(mini_repo, rel, field, malformed):
    """A record that fails its schema is reported by file, and a pass that
    reads records in their schema shape and crashes on it becomes one error
    naming that file (synthetic authoring campaign D2, whose unit-only repair
    left the same crash in every sibling record)."""
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    path = mini_repo / rel
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        _, front, body = text.split("---\n", 2)
        meta = yaml.safe_load(front)
        meta[field] = malformed
        path.write_text("---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + body,
                        encoding="utf-8")
    else:
        data = yaml.safe_load(text)
        data[field] = malformed
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    errors = [i for i in run(mini_repo) if i.severity == "E"]

    assert any(i.code == "SCHEMA" and i.path == rel for i in errors), [str(i) for i in errors]
    stopped = [i for i in errors if i.code == "SCHEMA-DEPENDENT"]
    assert all(rel in i.message for i in stopped), [str(i) for i in errors]


@pytest.mark.parametrize(("rel", "slot", "reference_code"), [
    ("curriculum/modules/module-demo/module.yaml", ("unit_order",), "REF-UNIT"),
    ("curriculum/modules/module-demo/source-map.yaml", ("sources", 0, "unit_routes"), "REF-UNIT"),
    ("curriculum/modules/module-demo/module.yaml", ("thematic_group_ids",), "REF-THEMATIC-GROUP"),
    ("work/active/workspace-demo/CONTEXT.md", ("unit_ids",), "REF-UNIT"),
    ("knowledge/notes/mathematics/note-demo.md", ("sources",), "REF-SOURCE"),
])
def test_scalar_id_list_is_schema_error_without_character_references(
    mini_repo, rel, slot, reference_code,
):
    from repo_builders import add_curriculum, add_manifest_fixtures

    add_curriculum(mini_repo)
    if rel.startswith("projects/"):
        add_manifest_fixtures(mini_repo)
    path = mini_repo / rel
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".md":
        _, front, body = text.split("---\n", 2)
        data = yaml.safe_load(front)
    else:
        data = yaml.safe_load(text)
    target = data
    for part in slot[:-1]:
        target = target[part]
    target[slot[-1]] = "not-a-list"
    if path.suffix == ".md":
        path.write_text("---\n" + yaml.safe_dump(data, sort_keys=False) + "---\n" + body,
                        encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    errors = [i for i in run(mini_repo) if i.severity == "E"]
    assert any(i.code == "SCHEMA" and i.path == rel for i in errors), errors
    assert not any(i.code == reference_code and i.path == rel for i in errors), errors


def test_schema_error_in_a_registry_partition_names_that_partition(mini_repo):
    """A partitioned registry is schema-checked as one merged document; the
    error must still name the partition file that holds the bad record, or the
    schema gate's SCHEMA-DEPENDENT message sends the operator to the wrong file."""
    partition = mini_repo / "sources" / "registry" / "extra.yaml"
    partition.parent.mkdir(parents=True)
    partition.write_text(yaml.safe_dump({"sources": [
        {"id": "source-extra-book", "title": "Extra Book", "type": "book",
         "authors": ["B. Author", {"name": "C. Author"}]},
    ]}), encoding="utf-8")

    schema = [i for i in run(mini_repo) if i.severity == "E" and i.code == "SCHEMA"]

    assert schema and all(i.path == "sources/registry/extra.yaml" for i in schema), \
        [str(i) for i in schema]


def test_a_crash_on_schema_valid_input_stays_loud(mini_repo, monkeypatch):
    """The schema gate contains only crashes on input already reported as
    schema-invalid; anywhere else a crash is a validator defect."""
    from learning_os.derive.validation.core import Validator

    def broken(self):
        raise TypeError("defect in a validation pass")

    monkeypatch.setattr(Validator, "check_links", broken)
    with pytest.raises(TypeError, match="defect in a validation pass"):
        run(mini_repo)


def test_living_docs_cannot_copy_a_manifest_version(mini_repo):
    readme = mini_repo / "README.md"
    readme.write_text(
        "Read manifest v99 and hope this prose changes when the producer does.\n",
        encoding="utf-8",
    )
    assert "CONTRACT-DOC-STATIC-VERSION" in codes(run(mini_repo), "E")


@pytest.mark.full_repo
def test_real_repository_has_no_errors(real_issues):
    issues = real_issues
    errors = [str(i) for i in issues if i.severity == "E"]
    assert errors == [], errors


@pytest.mark.parametrize(
    ("value", "scheme", "target"),
    [
        ("note://note-demo", "note", "note-demo"),
        ("material://source-demo-book/chapter.pdf", "material",
         "source-demo-book/chapter.pdf"),
        ("https://example.com/path", "https", "example.com/path"),
    ],
)
def test_reference_uri_parsing_is_independent_of_repository_state(
    value, scheme, target
):
    parsed = parse_reference_uri(value)
    assert parsed is not None
    assert (parsed.scheme, parsed.target) == (scheme, target)


@pytest.mark.parametrize(
    ("value", "kind", "resolved_target"),
    [
        ("#section", "skip", "#section"),
        ("mailto:reader@example.com", "skip", "mailto:reader@example.com"),
        ("obsidian://learningos-material?sha256=abc&page=1", "skip",
         "obsidian://learningos-material?sha256=abc&page=1"),
        ("note://note-demo", "uri", "note://note-demo"),
        ("../notes/note-demo.md#proof", "relative", "../notes/note-demo.md"),
    ],
)
def test_markdown_link_classification_has_a_pure_testable_seam(
    value, kind, resolved_target
):
    classified = classify_markdown_link(value)
    assert (classified.kind, classified.target) == (kind, resolved_target)


# ------------------------------------------------------------------ identity
def test_bad_id_pattern_rejected(mini_repo):
    f = mini_repo / "knowledge" / "concepts.yaml"
    data = yaml.safe_load(f.read_text())
    data["concepts"].append({"id": "concept-Bad_ID", "label": "Bad"})
    f.write_text(yaml.safe_dump(data))
    assert "ID-PATTERN" in codes(run(mini_repo), "E")


def test_gratuitous_suffix_warns(mini_repo):
    f = mini_repo / "knowledge" / "concepts.yaml"
    data = yaml.safe_load(f.read_text())
    data["concepts"].append({"id": "concept-orphan-02", "label": "Orphan"})
    f.write_text(yaml.safe_dump(data))
    assert "ID-SUFFIX" in codes(run(mini_repo), "W")


# ---------------------------------------------------------------- references
def test_unresolved_note_concept_is_error(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text().replace("concept-expected-value", "concept-ghost"))
    assert "REF-CONCEPT" in codes(run(mini_repo), "E")


def _source_plan_path_codes(mini_repo, plan_path, *, provenance="operator"):
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    study_map = (mini_repo / "curriculum" / "modules" / "module-demo" / "units"
                 / "unit-demo-l01" / "study-map.yaml")
    data = yaml.safe_load(study_map.read_text(encoding="utf-8"))
    data["source_plan"].update(path=plan_path, provenance=provenance)
    study_map.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return [issue.code for issue in run(mini_repo)
            if issue.code.startswith(("SOURCE-PLAN-PATH-", "URI-"))]


@pytest.mark.parametrize(("plan_path", "expected"), [
    # A repository file under any authored root, a reference URI, or a web address.
    ("work/active/workspace-demo/CONTEXT.md", []),
    ("curriculum/modules/module-demo/module.yaml", []),
    ("note://note-demo", []),
    ("https://example.org/roadmap", []),
    # A repository-relative file must exist wherever it lives; the archive is
    # where a completed workspace's cited paths end up.
    ("work/active/workspace-demo/outputs/gone.md", ["SOURCE-PLAN-PATH-MISSING"]),
    ("archive/workspaces/2026/workspace-gone/CONTEXT.md", ["SOURCE-PLAN-PATH-MISSING"]),
    ("curriculum/modules/module-ghost/source-map.yaml", ["SOURCE-PLAN-PATH-MISSING"]),
    ("curriculum/modules", ["SOURCE-PLAN-PATH-MISSING"]),
    ("Job/plans/job-track-demo.yaml", ["SOURCE-PLAN-PATH-MISSING"]),
    ("replace-with-reviewed-plan.yaml", ["SOURCE-PLAN-PATH-MISSING"]),
    # A path that leaves the repository resolves on one machine only.
    ("/Users/someone/workbench/module-plan.yaml", ["SOURCE-PLAN-PATH-EXTERNAL"]),
    ("../workbench/module-plan.yaml", ["SOURCE-PLAN-PATH-EXTERNAL"]),
    ("work/../../elsewhere/module-plan.yaml", ["SOURCE-PLAN-PATH-EXTERNAL"]),
    # A reference URI is held to the same rule as every other one.
    ("note://note-ghost", ["URI-NOTE"]),
])
def test_source_plan_path_resolves_from_the_repository(mini_repo, plan_path, expected):
    assert _source_plan_path_codes(mini_repo, plan_path) == expected


def test_source_plan_path_preserves_migrated_job_origin_label(mini_repo):
    assert _source_plan_path_codes(
        mini_repo, "Job/plans/job-track-demo.yaml", provenance="migrated-mini-plan",
    ) == []


def test_source_plan_path_rejects_a_symlink_outside_the_repository(mini_repo, tmp_path):
    external = tmp_path / "external-plan.yaml"
    external.write_text("plan: external\n", encoding="utf-8")
    link = mini_repo / "linked-plan.yaml"
    link.symlink_to(external)
    assert _source_plan_path_codes(mini_repo, link.name) == ["SOURCE-PLAN-PATH-EXTERNAL"]


def test_an_absolute_source_plan_path_is_external_even_when_the_file_exists(mini_repo):
    """The file being present on this machine is exactly what hid the defect."""
    present = mini_repo / "work" / "active" / "workspace-demo" / "CONTEXT.md"
    assert present.is_file()
    assert _source_plan_path_codes(mini_repo, str(present)) == ["SOURCE-PLAN-PATH-EXTERNAL"]


def test_relation_related_to_rejected(mini_repo):
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    data = yaml.safe_load(f.read_text())
    data["relations"].append({"from": "concept-variance", "type": "related-to",
                              "to": "concept-expected-value"})
    f.write_text(yaml.safe_dump(data))
    issues = codes(run(mini_repo), "E")
    assert "REL-TYPE" in issues or "SCHEMA" in issues


def test_duplicate_relation_edge_is_error(mini_repo):
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    data = yaml.safe_load(f.read_text())
    data["relations"].append(dict(data["relations"][0]))
    f.write_text(yaml.safe_dump(data))
    assert "REL-DUP" in codes(run(mini_repo), "E")


def _receipt(path, transaction_id, key):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({
        "id": transaction_id,
        "request": {"idempotency_key": key},
    }), encoding="utf-8")


def test_duplicate_idempotency_key_across_receipts_is_error(mini_repo):
    """Ledger loss + key reuse commits twice; the pair must be loud (JF-13)."""
    directory = mini_repo / "operations/transactions"
    _receipt(directory / "transaction-20260101-000000-001.yaml",
             "transaction-20260101-000000-001", "shared-key")
    _receipt(directory / "transaction-20260101-000001-001.yaml",
             "transaction-20260101-000001-001", "shared-key")
    messages = [str(i) for i in run(mini_repo) if i.severity == "E"]
    assert any("duplicate idempotency key 'shared-key'" in m for m in messages), messages
    _receipt(directory / "transaction-20260101-000001-001.yaml",
             "transaction-20260101-000001-001", "other-key")
    messages = [str(i) for i in run(mini_repo) if i.severity == "E"]
    assert not any("duplicate idempotency key" in m for m in messages), messages


def test_unreadable_idempotency_ledger_is_error_but_missing_is_fine(mini_repo):
    """Commit fails closed on a corrupt ledger; validate must say so (JF-13)."""
    ledger = mini_repo / "operations/transactions/idempotency.yaml"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("entries: [unclosed\n", encoding="utf-8")
    assert "TRANSACTION-IDEMPOTENCY" in codes(run(mini_repo), "E")
    ledger.unlink()
    assert "TRANSACTION-IDEMPOTENCY" not in codes(run(mini_repo), "E")


def test_retired_migration_provenance_is_rejected(mini_repo):
    """D-24: unreceipted or new type: migration-provenance YAML files fail validation."""
    mig_dir = mini_repo / "operations" / "migrations"
    mig_dir.mkdir(parents=True, exist_ok=True)
    bad = mig_dir / "ad-hoc-rename-v99.yaml"
    bad.write_text(
        "schema: 1\nid: ad-hoc-rename-v99\ntype: migration-provenance\n",
        encoding="utf-8",
    )
    assert "MIGRATION-PROVENANCE-RETIRED" in codes(run(mini_repo), "E")
    bad.unlink()
    assert "MIGRATION-PROVENANCE-RETIRED" not in codes(run(mini_repo), "E")


def _relations(mini_repo, rows):
    """Replace the relation registry with exactly ``rows``."""
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    f.write_text(yaml.safe_dump({"relations": rows}))
    return f


def test_the_mini_repo_prerequisite_graph_is_acyclic(mini_repo):
    assert "REL-PREREQ-CYCLE" not in codes(run(mini_repo), "E")


def test_a_two_node_prerequisite_cycle_is_error(mini_repo):
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "requires", "to": "concept-expected-value"},
        {"from": "concept-expected-value", "type": "requires", "to": "concept-variance"},
    ])
    issues = run(mini_repo)
    assert "REL-PREREQ-CYCLE" in codes(issues, "E")


def test_a_builds_on_cycle_is_not_a_prerequisite_error(mini_repo):
    """`builds-on` is a valid legacy kind but no longer a strict prerequisite."""
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "builds-on", "to": "concept-expected-value"},
        {"from": "concept-expected-value", "type": "builds-on", "to": "concept-variance"},
    ])
    issues = run(mini_repo)
    assert "REL-PREREQ-CYCLE" not in codes(issues, "E")


def test_the_reported_cycle_is_stable_across_runs(mini_repo):
    """A cycle error that names a different path each run is one nobody can act
    on, so the walk is sorted and the first cycle found is the one reported."""
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "requires", "to": "concept-expected-value"},
        {"from": "concept-expected-value", "type": "requires", "to": "concept-variance"},
    ])
    messages = {
        next(i.message for i in run(mini_repo) if i.code == "REL-PREREQ-CYCLE")
        for _ in range(3)
    }
    assert len(messages) == 1
    assert "->" in messages.pop()


def test_a_self_edge_is_reported_as_self_not_as_a_cycle(mini_repo):
    """REL-SELF already owns this case; the cycle rule must not double-report."""
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "requires", "to": "concept-variance"},
    ])
    issues = codes(run(mini_repo), "E")
    assert "REL-SELF" in issues


def test_a_semantic_cycle_is_allowed(mini_repo):
    """Two concepts may motivate each other. Only the strict subgraph is an
    order, and only an order can be violated by a cycle."""
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "motivates", "to": "concept-expected-value"},
        {"from": "concept-expected-value", "type": "motivates", "to": "concept-variance"},
    ])
    assert "REL-PREREQ-CYCLE" not in codes(run(mini_repo), "E")


def test_a_semantic_edge_does_not_close_a_strict_cycle(mini_repo):
    """The layers do not mix: a semantic edge back to a prerequisite is context,
    never a contradiction of the order."""
    _relations(mini_repo, [
        {"from": "concept-variance", "type": "requires", "to": "concept-expected-value"},
        {"from": "concept-expected-value", "type": "applies-in", "to": "concept-variance"},
    ])
    assert "REL-PREREQ-CYCLE" not in codes(run(mini_repo), "E")


# ----------------------------------------------------------------- ownership
def test_exam_date_duplication_in_coordination_is_error(mini_repo):
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    f = mini_repo / "work" / "COORDINATION.md"
    f.write_text(f.read_text().replace(
        "- Demo module deferred to 2. Termin (date lives in records/modules.yaml)",
        "- Demo module deferred to 2. Termin on 2026-10-09"))
    errors = [i for i in run(mini_repo) if i.code == "COORD-EXAM-DATE"]
    assert errors
    # #114 item 7: the owner is each module's module.yaml, not the
    # frozen records/modules.yaml snapshot.
    assert "each module's module.yaml" in errors[0].message
    assert "records/modules.yaml" not in errors[0].message


def test_an_archive_date_that_matches_an_attempt_is_not_an_exam_copy(mini_repo):
    """Real data: recording an AML sitting was refused because a workspace was
    archived on the same calendar day (blind trial, 30 October 2026)."""
    from repo_builders import add_curriculum

    add_curriculum(mini_repo)
    date = next(str(attempt["date"]) for module in load_repo(mini_repo).modules.values()
                for attempt in module.get("attempts", []) or [] if attempt.get("date"))
    f = mini_repo / "work" / "COORDINATION.md"
    f.write_text(f.read_text() + f"\n- Workspace archived {date} (`archive/workspaces/2026/`).\n")
    assert "COORD-EXAM-DATE" not in codes(run(mini_repo), "E")
    f.write_text(f.read_text() + f"\n- The sitting moved to {date}.\n")
    assert "COORD-EXAM-DATE" in codes(run(mini_repo), "E")


def test_generated_reference_in_canonical_file_is_error(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text() + "\nSee generated/concept-index.md for the list.\n")
    assert "GEN-INPUT" in codes(run(mini_repo), "E")


def test_a_complaint_may_quote_a_missing_generated_directory(mini_repo):
    """Evidence about the system is not a dependency on the system.

    A dated complaint records what an agent observed. A sentence naming the
    missing generated-output directory is that observation, and blocking it
    would block the very workflow the rule exists to protect (LearningOS #4).
    """
    complaint = mini_repo / "work" / "complaints" / "2026-10-21-observed.md"
    complaint.parent.mkdir(parents=True, exist_ok=True)
    complaint.write_text(
        "# Structural failure observed\n\n"
        "Observed: the archive lacked the gitignored `generated/` and "
        "`bases/` directories.\n",
        encoding="utf-8")
    assert "GEN-INPUT" not in codes(run(mini_repo), "E")


def test_a_complaint_may_name_a_generated_artifact(mini_repo):
    """Nothing derives from a complaint, so it cannot consume a derived file."""
    complaint = mini_repo / "work" / "complaints" / "2026-10-21-observed.md"
    complaint.parent.mkdir(parents=True, exist_ok=True)
    complaint.write_text(
        "# Structural failure observed\n\n"
        "The apply refused with TREE-MISSING for `generated/manifest.json` "
        "and `bases/`.\n",
        encoding="utf-8")
    assert "GEN-INPUT" not in codes(run(mini_repo), "E")


def test_a_bare_directory_mention_is_not_a_generated_dependency(mini_repo):
    """`generated/` alone names no artifact; `generated/<name>` does."""
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(
        note.read_text() + "\nThe rebuildable tree lives in `generated/`.\n")
    assert "GEN-INPUT" not in codes(run(mini_repo), "E")


def test_a_view_shaped_like_a_directory_is_a_named_error_not_a_crash(mini_repo):
    manifest = mini_repo / "generated/manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.mkdir(exist_ok=True)
    issues = [i for i in run(mini_repo)
              if i.code == "GEN-JSON" and i.severity == "E"]
    assert len(issues) == 1, [str(i) for i in run(mini_repo)]
    assert "directory" in str(issues[0]) and "rebuild" in str(issues[0])


def test_a_view_shaped_like_a_broken_symlink_names_the_symlink(mini_repo):
    manifest = mini_repo / "generated/manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.symlink_to(mini_repo / "generated/nowhere.json")
    issues = [i for i in run(mini_repo)
              if i.code == "GEN-JSON" and i.severity == "E"]
    assert len(issues) == 1, [str(i) for i in run(mini_repo)]
    assert "symlink" in str(issues[0]) and "rebuild" in str(issues[0])


def test_crosswalk_judgment_table_warns(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    text = note.read_text().replace("role: synthesis", "role: crosswalk")
    text += textwrap.dedent("""
        | Book | Strengths | Weaknesses |
        |---|---|---|
        | Demo | good | bad |
        """)
    note.write_text(text)
    assert "CROSSWALK-TABLE" in codes(run(mini_repo), "W")


# ------------------------------------------------------------------- modules
def test_registered_must_be_latest_attempt(mini_repo):
    f, data = _module_data(mini_repo)
    data["attempts"] = [
        {"termin": 1, "date": "2026-07-27", "result": "registered"},
        {"termin": 2, "date": "2026-10-09", "result": "withdrawn"},
    ]
    f.write_text(yaml.safe_dump(data))
    assert "MOD-REGISTERED" in codes(run(mini_repo), "E")


def test_grade_only_on_passed(mini_repo):
    f, data = _module_data(mini_repo)
    data["attempts"][0]["grade"] = 2.0
    f.write_text(yaml.safe_dump(data))
    assert "MOD-GRADE" in codes(run(mini_repo), "E")


def test_attempt_dates_must_be_ordered(mini_repo):
    f, data = _module_data(mini_repo)
    data["attempts"] = list(reversed(data["attempts"]))
    # keep 'registered only on latest' satisfied
    data["attempts"][0]["result"] = "withdrawn"
    data["attempts"][1]["result"] = "registered"
    f.write_text(yaml.safe_dump(data))
    assert "MOD-ORDER" in codes(run(mini_repo), "E")


def test_structured_exam_ranges_must_be_forward_and_unique(mini_repo):
    f, data = _module_data(mini_repo)
    data["examination"] = {
        "type": "klausur",
        "sittings": [
            {"termin": 2, "date": "2026-10-09", "end_date": "2026-10-08"},
            {"termin": 2, "date": "2026-10-09", "end_date": "2026-10-08"},
        ],
        "registration_windows": [
            {"opens": "2026-09-10", "closes": "2026-08-31", "label": "Gate"},
        ],
    }
    f.write_text(yaml.safe_dump(data))
    result = set(codes(run(mini_repo), "E"))
    assert {"MOD-SITTING-DUP", "MOD-SITTING-RANGE", "MOD-REGISTRATION-RANGE"} <= result


# --------------------------------------------------------------------- files
def test_note_filename_must_equal_id(mini_repo):
    old = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    old.rename(old.with_name("wrong-name.md"))
    assert "FILE-NAME" in codes(run(mini_repo), "E")


def test_missing_attachment_is_error(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text().replace(
        "sources: [source-demo-book]",
        "sources: [source-demo-book]\nattachments:\n"
        "  - knowledge/attachments/note-demo/page-01.jpg"))
    assert "ATTACH-MISSING" in codes(run(mini_repo), "E")


# ---------------------------------------------------------------- workspaces
def test_missing_workspace_section_is_error(mini_repo):
    ctx = mini_repo / "work" / "active" / "workspace-demo" / "CONTEXT.md"
    ctx.write_text(ctx.read_text().replace("## Next Action\n\nDo the demo thing.\n", ""))
    assert "WS-SECTION" in codes(run(mini_repo), "E")


def test_workspace_count_warning_at_8_plus(mini_repo):
    base = mini_repo / "work" / "active"
    template = (base / "workspace-demo" / "CONTEXT.md").read_text()
    for i in range(2, 10):
        wid = f"workspace-demo-{i:02d}"
        d = base / wid
        d.mkdir()
        (d / "CONTEXT.md").write_text(template.replace("workspace-demo", wid))
    assert "WS-COUNT" in codes(run(mini_repo), "W")


# --------------------------------------------------------------------- links
def test_broken_internal_link_is_error(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text() + "\n[missing](./does-not-exist.md)\n")
    assert "LINK-BROKEN" in codes(run(mini_repo), "E")


# A title, angle brackets or parentheses in the destination used to hide a
# link from the check entirely: no LINK-BROKEN, no LINK-ESCAPE.
@pytest.mark.parametrize("link,code", [
    ('[missing](./does-not-exist.md "a title")', "LINK-BROKEN"),
    ("[missing](./does-not-exist.md 'a title')", "LINK-BROKEN"),
    ("[missing](./does-not-exist.md (a title))", "LINK-BROKEN"),
    ("[missing](<./does not exist.md>)", "LINK-BROKEN"),
    ("[missing](./does-not-(exist).md)", "LINK-BROKEN"),
    ('[out](../../../../outside.md "a title")', "LINK-ESCAPE"),
    ("[out](<../../../../outside.md>)", "LINK-ESCAPE"),
])
def test_titled_and_bracketed_links_are_checked(mini_repo, link, code):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text() + f"\n{link}\n")
    assert code in codes(run(mini_repo), "E")


@pytest.mark.parametrize("link", [
    '[self](./note-demo.md "the same note")',
    "[self](<./note-demo.md>)",
    '[site](https://example.org/a_(b) "external")',
    '`[quoted](./does-not-exist.md "in a code span")`',
    '```\n[quoted](./does-not-exist.md "in a fenced block")\n```',
])
def test_resolving_external_and_quoted_links_raise_nothing(mini_repo, link):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text() + f"\n{link}\n")
    found = codes(run(mini_repo), "E")
    assert "LINK-BROKEN" not in found and "LINK-ESCAPE" not in found


@pytest.mark.parametrize("uri,target", [
    ("material://book/lecture.pdf#page=2", "book/lecture.pdf"),
    ("material://book/lecture.pdf?x=1", "book/lecture.pdf"),
    ("material://book/lecture.pdf?x=1#page=2", "book/lecture.pdf"),
    ("note://note-a#section?not-a-query", "note-a"),
])
def test_reference_parser_ends_a_material_path_at_its_selector(uri, target):
    assert parse_reference_uri(uri).target == target


def test_material_uri_unresolved_is_warning_not_error(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    note.write_text(note.read_text() + "\n[slides](material://source-demo-book/deck.pdf)\n")
    issues = run(mini_repo)
    assert "URI-MATERIAL" in codes(issues, "W")
    assert "URI-MATERIAL" not in codes(issues, "E")


def test_compact_mode_without_report_keeps_warning_details(mini_repo, repo_root):
    """Compact verification stays readable without hiding the warning debt."""
    import subprocess
    import sys

    script = repo_root / "tools" / "validate.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--compact", "--no-report",
         "--root", str(mini_repo)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    for issue in run(mini_repo):
        assert str(issue) in proc.stdout
    assert lines[-1].endswith("OK") or "OK (" in lines[-1]
    assert "warning(s)" in lines[-1]


def test_validate_permission_error_on_report_gives_clean_hint(mini_repo, monkeypatch, capsys):
    import os
    import sys
    from pathlib import Path

    import validate as validate_tool

    real_open = os.open

    def deny_report(path, *args, **kwargs):
        if Path(os.fsdecode(path)).name.startswith(".validation-report.md.tmp-"):
            raise PermissionError(1, "Operation not permitted")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_report)
    monkeypatch.delenv("LOS_GATE_SOCK", raising=False)
    monkeypatch.setattr(sys, "argv", ["validate.py", "--compact", "--root", str(mini_repo)])
    rc = validate_tool.main()
    captured = capsys.readouterr()
    assert rc == 2
    assert "--no-report" in captured.err
    assert "Traceback" not in captured.err

    monkeypatch.setenv("LOS_GATE_SOCK", "/tmp/study.sock")
    rc_study = validate_tool.main()
    captured_study = capsys.readouterr()
    assert rc_study == 2
    assert "--no-report" in captured_study.err
    assert "seal_envelope.py --submit" in captured_study.err
    assert "materials/" in captured_study.err


# ----------------------------------------------- domain slugs (Atlas v22 #2)
_BAD_DOMAIN_SLUGS = ["Medical Imaging", "medicine/imaging", "Medical_AI", "../escape",
                     "ungrouped", "-lead", "trail-", "double--dash", "medical.imaging"]


@pytest.mark.parametrize("hint", _BAD_DOMAIN_SLUGS)
def test_concept_domain_hint_must_be_a_kebab_slug(mini_repo, hint):
    path = mini_repo / "knowledge" / "concepts.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["concepts"][0]["domain_hints"] = ["mathematics", hint]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    issues = [i for i in run(mini_repo) if i.code == "CONCEPT-DOMAIN-HINT"]
    assert [i.severity for i in issues] == ["E"], [str(i) for i in issues]
    assert hint in str(issues[0])


def test_valid_domain_hints_and_aliases_pass(mini_repo):
    path = mini_repo / "knowledge" / "concepts.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["concepts"][0]["domain_hints"] = [
        "medical-imaging", "ml-systems", "statistics", "software", "mathematics", "a1-b2"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    issues = run(mini_repo)
    assert "CONCEPT-DOMAIN-HINT" not in codes(issues)
    assert codes(issues, "E") == [], [str(i) for i in issues]


@pytest.mark.parametrize("bucket", ["Medical Imaging", "Medical_AI", "ungrouped", "medical.imaging"])
def test_note_bucket_folder_must_be_a_kebab_slug(mini_repo, bucket):
    from learning_os.derive.projection.atlas import note_domain_bucket

    notes = mini_repo / "knowledge" / "notes"
    target = notes / bucket / "note-demo.md"
    target.parent.mkdir(parents=True)
    (notes / "mathematics" / "note-demo.md").rename(target)
    issues = [i for i in run(mini_repo) if i.code == "NOTE-DOMAIN-BUCKET"]
    assert [i.severity for i in issues] == ["E"], [str(i) for i in issues]
    # The projection never publishes the invalid folder as a domain.
    assert note_domain_bucket(target, notes) == "cross-domain"


def test_valid_note_bucket_folders_pass_and_resolve(mini_repo):
    from learning_os.derive.projection.atlas import note_domain_bucket

    notes = mini_repo / "knowledge" / "notes"
    target = notes / "medical-imaging" / "deeper" / "note-demo.md"
    target.parent.mkdir(parents=True)
    (notes / "mathematics" / "note-demo.md").rename(target)
    assert "NOTE-DOMAIN-BUCKET" not in codes(run(mini_repo))
    assert note_domain_bucket(target, notes) == "medical-imaging"
    assert note_domain_bucket(notes / "ml-systems" / "x.md", notes) == "systems"
    assert note_domain_bucket(notes / "x.md", notes) == "cross-domain"
    assert note_domain_bucket(mini_repo / "elsewhere" / "x.md", notes) == "cross-domain"
