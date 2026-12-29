"""CLI gateway tests (ADR-006): los.py status/--json, capture, delegation,
and the reading-room / adoption additions to the generator."""

from __future__ import annotations

import datetime as _dt
import json

import pytest
import yaml
from gateway_helpers import approved_v2_call, file_sha256, request_artifact_id
from repo_builders import add_curriculum, run_los, write_yaml

from learning_os.derive.projection import adoption_counts, generate_all
from learning_os.derive.projection.modules_view import academic_deadlines as _academic_deadlines
from learning_os.derive.projection.modules_view import exam_spine_lines as _exam_spine_lines
from learning_os.store.loader import load_repo


# ----------------------------------------------------------------- status
def test_status_json_shape_and_counts(mini_repo):
    add_curriculum(mini_repo)
    proc = run_los(mini_repo, "status", "--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert {"learning_os", "root", "counts", "adoption",
            "exam_spine", "validation"} <= set(payload)
    c = payload["counts"]
    assert c["notes"] == 1
    assert c["concepts"] == 2
    assert c["sources"] == 1
    assert c["active_workspaces"] == 1
    assert c["inbox_items"] == 0
    assert c["inbox_files"] == 0
    # the fixture registers a 2. Termin attempt — it must be on the spine
    assert payload["exam_spine"][0]["date"] == "2026-10-09"
    assert payload["exam_spine"][0]["termin"] == 2
    assert payload["adoption"] == {"notes_reviewed": 0, "notes_with_evidence": 0}


def test_status_counts_match_manifest_programs_and_modules(mini_repo):
    # F3: status counted repo.programs/repo.modules raw, so the quarantined
    # program and compatibility-only (project-migrated) modules inflated it
    # past bootstrap --brief, which reports the manifest's projected counts.
    add_curriculum(mini_repo)
    write_yaml(mini_repo / "curriculum/programs/program-quarantined.yaml", {
        "id": "program-quarantined", "type": "program", "title": "Quarantined",
        "kind": "quarantine", "status": "quarantined", "default": False,
        "semester_bound": False, "semesters": [],
    })
    compat_dir = mini_repo / "curriculum/modules/module-compat"
    write_yaml(compat_dir / "module.yaml", {
        "id": "module-compat", "type": "module", "kind": "project",
        "area_id": "program-bachelors", "title": "Migrated",
        "status": "active", "unit_order": [], "source_map": "source-map.yaml",
        "compatibility_only": True, "migrated_to": "project-compat",
    })
    write_yaml(compat_dir / "source-map.yaml", {
        "type": "module-source-map", "module_id": "module-compat",
        "sources": [],
    })
    status = run_los(mini_repo, "status", "--json")
    assert status.returncode == 0, status.stderr
    counts = json.loads(status.stdout)["counts"]
    assert counts["programs"] == 1
    assert counts["programs_quarantined"] == 1
    assert counts["modules"] == 1
    assert counts["modules_compatibility_only"] == 1
    brief = run_los(mini_repo, "bootstrap", "--brief")
    assert brief.returncode == 0, brief.stderr
    manifest_counts = json.loads(brief.stdout)["counts"]
    assert counts["programs"] == manifest_counts["programs"]
    assert counts["modules"] == manifest_counts["modules"]


def test_status_human_output_mentions_validation(mini_repo):
    proc = run_los(mini_repo, "status")
    assert proc.returncode == 0, proc.stderr
    assert "validation:" in proc.stdout
    assert "notes 1" in proc.stdout


def test_status_counts_a_folder_drop_once_and_its_files_recursively(mini_repo):
    # #114 item 2: `inbox_items` keeps its top-level meaning while
    # `inbox_files` agrees with `inbox-list` by construction.
    drop = mini_repo / "work/inbox/drop-001"
    drop.mkdir(parents=True)
    for name in ("a.md", "b.md", "c.md"):
        (drop / name).write_text("capture\n", encoding="utf-8")
    (mini_repo / "work/inbox/top.md").write_text("capture\n", encoding="utf-8")
    proc = run_los(mini_repo, "status", "--json")
    assert proc.returncode == 0, proc.stderr
    counts = json.loads(proc.stdout)["counts"]
    assert counts["inbox_items"] == 2
    assert counts["inbox_files"] == 4
    listed = run_los(mini_repo, "inbox-list")
    assert listed.returncode == 0, listed.stderr
    assert len(json.loads(listed.stdout)) == counts["inbox_files"]
    human = run_los(mini_repo, "status")
    assert human.returncode == 0, human.stderr
    assert "inbox 2 top-level · 4 files" in human.stdout


def test_status_exits_1_on_validation_errors_but_still_reports(mini_repo):
    note = mini_repo / "knowledge/notes/mathematics/note-demo.md"
    note.rename(note.with_name("renamed-demo.md"))
    proc = run_los(mini_repo, "status")
    assert proc.returncode == 1, proc.stderr
    assert "error(s)" in proc.stdout
    assert "notes 1" in proc.stdout
    json_proc = run_los(mini_repo, "status", "--json")
    assert json_proc.returncode == 1, json_proc.stderr
    assert json.loads(json_proc.stdout)["validation"]["ok"] is False


@pytest.mark.parametrize("flag", [[], ["--json"]])
def test_status_refuses_unreadable_canonical_file(mini_repo, flag):
    concepts = mini_repo / "knowledge/concepts.yaml"
    concepts.write_text(
        concepts.read_text(encoding="utf-8") + "\nbroken: [unclosed\n",
        encoding="utf-8")
    proc = run_los(mini_repo, "status", *flag)
    assert proc.returncode == 2, proc.stderr
    assert "knowledge/concepts.yaml" in proc.stderr
    assert not proc.stdout


def _strip_attempts(mini_repo):
    modules_path = mini_repo / "records/modules.yaml"
    data = yaml.safe_load(modules_path.read_text(encoding="utf-8"))
    for module in data["modules"]:
        module["attempts"] = []
    modules_path.write_text(yaml.safe_dump(data), encoding="utf-8")


def test_status_exam_line_names_module_files_not_frozen_snapshot(mini_repo):
    _strip_attempts(mini_repo)
    proc = run_los(mini_repo, "status")
    assert proc.returncode == 0, proc.stderr
    assert "no registered attempt in any module's module.yaml" in proc.stdout
    assert "records/modules.yaml" not in proc.stdout


def test_module_view_exam_line_names_module_files_not_frozen_snapshot(mini_repo):
    _strip_attempts(mini_repo)
    lines = _exam_spine_lines(load_repo(mini_repo))
    assert "(no registered attempt in any module's module.yaml)" in lines
    assert not any("records/modules.yaml" in line for line in lines)


def test_exam_spine_pending_lists_both_missing_fact_states(mini_repo):
    # #114 item 3: pending means no attempt recorded — an upcoming
    # sitting reads `registration not recorded` (the brief's phrase),
    # an elapsed one `unrecorded`. The manifest keeps `unregistered`.
    add_curriculum(mini_repo)
    module_path = mini_repo / "curriculum/modules/module-demo/module.yaml"
    module = yaml.safe_load(module_path.read_text(encoding="utf-8"))
    future = (_dt.date.today() + _dt.timedelta(days=30)).isoformat()
    module["examination"]["sittings"][1]["date"] = future
    module["attempts"] = [att for att in module["attempts"]
                          if att.get("termin") != 2]
    write_yaml(module_path, module)
    repo = load_repo(mini_repo)
    rows = [row for row in _academic_deadlines(repo)
            if row.get("kind") == "exam" and row.get("termin") in (2, 3)]
    assert {row["registration_state"] for row in rows} == {
        "unregistered", "unrecorded"}
    lines = _exam_spine_lines(repo)
    assert "**Sittings with no registered attempt yet:**" in lines
    pending = [line for line in lines
               if "registration not recorded" in line or "unrecorded" in line]
    assert len(pending) == 2
    assert any("registration not recorded" in line for line in pending)
    assert any("— unrecorded" in line for line in pending)
    assert not any("not registered" in line for line in lines)


# ---------------------------------------------------------------- capture
def test_capture_text_lands_in_inbox_and_routing_stays_operator(mini_repo):
    key = "capture-half-formed-001"
    proc = approved_v2_call(
        mini_repo,
        capability="capture.create",
        payload={"text": "a half-formed thought", "title": "Half formed"},
        artifact_ids=[request_artifact_id("capture.create", key)],
        idempotency_key=key,
    )
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    assert response["ok"] is True
    assert response["receipt_path"]
    inbox = mini_repo / "work" / "inbox"
    files = [f for f in inbox.iterdir() if f.suffix == ".md"]
    assert len(files) == 1
    body = files[0].read_text(encoding="utf-8")
    assert "a half-formed thought" in body
    assert "# Half formed" in body
    assert response["result"]["captured"] == files[0].relative_to(mini_repo).as_posix()


def test_capture_direct_cli_write_is_refused(mini_repo):
    proc = run_los(mini_repo, "capture", "--text", "must use the gateway")
    assert proc.returncode == 2
    assert "GatewayEnvelopeV2" in proc.stderr
    assert not list((mini_repo / "work" / "inbox").glob("*.md"))


def test_capture_empty_input_fails_cleanly(mini_repo):
    proc = run_los(mini_repo, "capture", "--text", "   ")
    assert proc.returncode == 2
    assert not list((mini_repo / "work" / "inbox").glob("*.md"))


def test_capture_file_copy(mini_repo, tmp_path):
    src = tmp_path / "photo-notes.txt"
    src.write_text("scanned scribbles", encoding="utf-8")
    key = "capture-photo-notes-001"
    proc = approved_v2_call(
        mini_repo,
        capability="capture.create",
        payload={"file": str(src), "file_sha256": file_sha256(src)},
        artifact_ids=[request_artifact_id("capture.create", key)],
        idempotency_key=key,
    )
    assert proc.returncode == 0, proc.stderr
    copied = mini_repo / "work" / "inbox" / "photo-notes.txt"
    assert copied.read_text(encoding="utf-8") == "scanned scribbles"
    assert src.exists()  # capture copies; it never destroys the original


# ------------------------------------------------------------- delegation
def test_validate_delegates_and_passes_on_clean_repo(mini_repo):
    proc = run_los(mini_repo, "validate")
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "0 error(s)" in proc.stdout


def test_generate_delegates_and_writes_reading_room(mini_repo):
    proc = run_los(mini_repo, "generate")
    assert proc.returncode == 0, proc.stderr
    room = mini_repo / "generated" / "reading-room.md"
    assert room.exists()
    assert "GENERATED" in room.read_text(encoding="utf-8")[:400]


# ------------------------------------------- reading room & adoption view
def test_reading_room_composes_the_views(mini_repo):
    add_curriculum(mini_repo)
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    room = outputs["reading-room.md"]
    assert "2026-10-09" in room                      # exam spine (registered)
    assert "workspace-demo" in room                  # active workspace + next
    assert "Do the demo thing." in room
    assert "note-demo.md" in room                    # recently changed notes
    assert "coordination-view.md" in room            # links into deeper views
    assert "reports/health.md" in room
    assert "reviewed: 0/1" in room                   # adoption line


def test_health_carries_adoption_section(mini_repo):
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    health = outputs["reports/health.md"]
    assert "Review & evidence adoption" in health
    assert "`reviewed` date: 0/1" in health
    assert "`evidence` entries: 0/1" in health


# ---------------------------------------------------------- concept canvas
def test_concept_canvas_is_valid_json_canvas(mini_repo):
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    f.write_text(yaml.safe_dump({"relations": [
        {"from": "concept-variance", "type": "requires",
         "to": "concept-expected-value"},
    ]}))
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    data = json.loads(outputs["concept-canvas.canvas"])
    assert "_generated" in data
    node_ids = {n["id"] for n in data["nodes"]}
    assert node_ids == {"concept-expected-value", "concept-variance"}
    for n in data["nodes"]:
        assert {"id", "type", "text", "x", "y", "width", "height"} <= set(n)
    # Study order, not the canonical sentence (ADR-016 decision 3). The
    # strict relation reads "variance requires expected value"; the arrow has to
    # point at what you learn second.
    [edge] = data["edges"]
    assert edge["fromNode"] == "concept-expected-value"
    assert edge["fromSide"] == "right"
    assert edge["toNode"] == "concept-variance"
    assert edge["toSide"] == "left"
    assert edge["label"] == "prerequisite for (requires)"
    # Identity is canonical and unchanged, so this is a direction fix rather
    # than a rewrite of every edge in the file.
    assert edge["id"] == "concept-variance--requires--concept-expected-value"
    # prerequisite-depth layout: the dependent sits one layer right of its prereq
    xs = {n["id"]: n["x"] for n in data["nodes"]}
    assert xs["concept-variance"] > xs["concept-expected-value"]
    # note links rendered on the concept card
    ev = next(n for n in data["nodes"] if n["id"] == "concept-expected-value")
    assert "note-demo" in ev["text"]


def test_a_semantic_canvas_edge_keeps_its_canonical_direction(mini_repo):
    """Only the strict subgraph is a learning order, so only it is redrawn.

    A semantic arrow that flipped would assert an order the relation does not
    carry — the exact confusion ADR-016 decision 2 exists to prevent.
    """
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    f.write_text(yaml.safe_dump({"relations": [
        {"from": "concept-variance", "type": "applies-in",
         "to": "concept-expected-value"},
    ]}))
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    [edge] = json.loads(outputs["concept-canvas.canvas"])["edges"]
    assert edge["fromNode"] == "concept-variance"
    assert edge["fromSide"] == "left"
    assert edge["toNode"] == "concept-expected-value"
    assert edge["toSide"] == "right"
    assert edge["label"] == "applies-in"


def test_the_canvas_and_the_mermaid_map_agree_on_study_direction(mini_repo):
    """Both are generated from one relation set. A test that asserts one and
    not the other proves nothing — and until 2026-09-04 they disagreed."""
    f = mini_repo / "knowledge" / "concept-relations.yaml"
    f.write_text(yaml.safe_dump({"relations": [
        {"from": "concept-variance", "type": "requires",
         "to": "concept-expected-value"},
    ]}))
    outputs = generate_all(load_repo(mini_repo), generated_at="T1")
    [edge] = json.loads(outputs["concept-canvas.canvas"])["edges"]
    concept_map = outputs["concept-map.md"]

    # The map says so in its own header, and draws the strict `requires` edge
    # solid with the prerequisite on the left.
    assert "Arrows point from prerequisite to dependent" in concept_map
    [arrow] = [ln for ln in concept_map.splitlines()
               if "-->" in ln or "-.->" in ln]
    left, right = arrow.split("->")
    assert "concept_expected_value" in left
    assert "concept_variance" in right

    # The canvas edge runs between the same two concepts in the same order.
    assert edge["fromNode"] == "concept-expected-value"
    assert edge["toNode"] == "concept-variance"


def test_adoption_counts_flag_drift_past_review(mini_repo):
    note = mini_repo / "knowledge" / "notes" / "mathematics" / "note-demo.md"
    text = note.read_text(encoding="utf-8")
    note.write_text(text.replace("created: 2026-07-16",
                                 "created: 2026-07-16\nreviewed: 2026-07-20"),
                    encoding="utf-8")
    ad = adoption_counts(load_repo(mini_repo))
    assert ad["notes_reviewed"] == 1
    # mini_repo has no Git history -> the note counts as changed-since-review
    assert ad["changed_since_review"] == ["note-demo"]


# ------------------------------------------------- F11: --json and usage
#: Every read command whose output is always JSON accepts --json as a no-op.
#: Each entry is (subcommand, argv tail satisfying its required arguments).
JSON_NOOP_COMMANDS = [
    ("ability-context", []),
    ("ai-action-list", []),
    ("ai-action-status", ["ai-request-demo"]),
    ("ai-action-validate-delivery", ["delivery-demo"]),
    ("atlas-context", ["concept-expected-value"]),
    ("backup-verify", ["--manifest", "M", "--restored-core", "C",
                       "--restored-ui", "U", "--restored-materials", "T"]),
    ("bootstrap", ["--brief"]),
    ("inbox-list", []),
    ("inbox-read", ["drop.md"]),
    ("inspect", ["note-demo"]),
    ("legacy-archive-inspect", ["--archive-root", "A", "--allowlist", "L"]),
    ("material-span", ["unit-demo-l01", "route-demo"]),
    ("module-list", []),
    ("note-read", ["note-demo"]),
    ("operations", []),
    ("plan-edit-context", ["unit-demo-l01"]),
    ("program-list", []),
    ("related", ["note-demo"]),
    ("runtime-session", ["--requirement", "req-demo"]),
    ("search", ["demo"]),
    ("semantic", ["--list"]),
    ("unit-list", []),
]


@pytest.mark.parametrize("command,tail", JSON_NOOP_COMMANDS)
def test_json_only_reads_accept_json_as_a_noop(command, tail):
    import los

    args = los.build_parser().parse_args([command, *tail, "--json"])
    assert args.json is True


def test_json_flag_keeps_read_bytes_identical(mini_repo):
    plain = run_los(mini_repo, "bootstrap", "--brief")
    assert plain.returncode == 0, plain.stderr
    flagged = run_los(mini_repo, "bootstrap", "--brief", "--json")
    assert flagged.returncode == 0, flagged.stderr
    assert flagged.stdout == plain.stdout

    plain = run_los(mini_repo, "inspect", "note-demo")
    assert plain.returncode == 0, plain.stderr
    flagged = run_los(mini_repo, "inspect", "note-demo", "--json")
    assert flagged.returncode == 0, flagged.stderr
    assert flagged.stdout == plain.stdout


def test_capability_backed_commands_take_only_the_approved_noop_json_flag(
        repo_root):
    """Backed commands take no functional --json (F11, as amended by S14).

    ``capture`` and ``garden-seed-create`` already shipped a functional
    --json before this round. SPEC 9.4 (b) extends every other backed
    JSON-by-default command with the approved no-op flag instead: a ``json``
    action is allowed only with a PLAN D16 ``cli.<subcommand>`` approval,
    and only in the no-op shape (store_true, default False). Payload purity
    stays guarded by test_no_capability_schema_gains_a_json_property.
    """
    import los
    from learning_os.store.contracts.capability_catalog import command_definitions
    from learning_os.store.contracts.payloads import subparsers

    approvals = yaml.safe_load(
        (repo_root / "tests/architecture/surface-approvals.yaml")
        .read_text(encoding="utf-8"))
    entries = approvals["approvals"]
    allowed = {entry["key"][len("cli."):] for entry in entries
               if entry.get("plan_ref") == "PLAN D16"
               and entry["key"].startswith("cli.")}
    assert allowed, "no D16 approvals: the (b) set would be vacuous"
    parsers = subparsers(los.build_parser())
    grandfathered = {"capture", "garden-seed-create"}
    for definition in command_definitions(repo_root).values():
        command = definition.cli_command or ""
        if command in grandfathered:
            continue
        parser = parsers[command]
        flagged = [action for action in parser._actions
                   if action.dest == "json"]
        assert len(flagged) <= 1, command
        if not flagged:
            continue
        assert command in allowed or _born_with_json(entries, definition), (
            f"{command}: unapproved --json")
        action = flagged[0]
        assert type(action).__name__ == "_StoreTrueAction", command
        assert action.default is False and action.const is True, command


def _born_with_json(entries, definition) -> bool:
    """Whether a command born after the base carries a complete creation approval.

    A command that did not exist at the comparison base is born with the
    no-op flag; its approval is the explicit creation approval — the cli
    row, its request schema and its catalog entry under one plan
    reference — not a D16 conversion of a command that was never there.
    A partial set is not an approval.
    """
    command = definition.cli_command or ""
    required = {
        f"cli.{command}",
        f"request_schemas.{definition.name}.schema.json",
        f"catalog.commands.{definition.name}",
    }
    rows = [entry for entry in entries
            if entry.get("change") == "added" and entry.get("key") in required]
    if {row["key"] for row in rows} != required:
        return False
    return len({row.get("plan_ref") for row in rows}) == 1


def test_no_capability_schema_gains_a_json_property(repo_root):
    from learning_os.store.contracts.capability_catalog import command_definitions
    from learning_os.store.contracts.payload_records import resolve_all
    from learning_os.store.contracts.payloads import all_payload_schemas

    schemas = all_payload_schemas(
        repo_root, command_definitions(repo_root),
        payload_records=resolve_all(repo_root))
    assert len(schemas) == 53
    for name, schema in schemas.items():
        assert "json" not in schema["properties"], name


@pytest.mark.parametrize("argv,usage,err", [
    (["inspect", "X", "--bogus"], "usage: los inspect",
     "unrecognized arguments: --bogus"),
    (["search", "demo", "--bogus"], "usage: los search",
     "unrecognized arguments: --bogus"),
    # A missing required positional still reports the subcommand's usage.
    (["inspect", "--bogus"], "usage: los inspect", "required: id"),
])
def test_unrecognized_argument_prints_subcommand_usage(mini_repo, argv, usage,
                                                      err):
    proc = run_los(mini_repo, *argv)
    assert proc.returncode == 2
    assert proc.stderr.startswith(usage), proc.stderr
    assert err in proc.stderr
    # Not the root listing of all ~93 subcommands.
    assert "ai-action-list" not in proc.stderr
    assert "workspace-next-action" not in proc.stderr


def test_root_error_still_prints_root_usage(mini_repo):
    proc = run_los(mini_repo, "--bogus")
    assert proc.returncode == 2
    assert proc.stderr.startswith("usage: los [-h]"), proc.stderr
    assert "los: error:" in proc.stderr


# ------------------------------------------- generated parser (S12 correction 1)
#
# Production declares no nonempty command defaults and no
# store_const/append_const/count/extend action, so these drive the real
# build_parser/_add_property against synthetic request trees. The
# production binding count and baseline bytes are pinned below.

_SYNTH_HANDLER = "learning_os.app.handlers.passthrough.validate_command"


def _synth_cli(action, flags, default=None, required=False, type=None,
               nargs=None, const=None, choices=None, metavar=None):
    return {
        "flags": list(flags), "position": None, "action": action,
        "nargs": nargs, "const": const, "default": default, "type": type,
        "choices": choices, "metavar": metavar, "required": required,
        "stdin": False, "transport_only": False, "envelope_owned": False,
    }


def _synth_command(name, properties=None, defaults=None, handler=None):
    cmd = {
        "name": name, "help": f"{name} help",
        "description": f"{name} description", "epilog": None,
        "handler": handler or _SYNTH_HANDLER,
        "defaults": defaults if defaults is not None else {},
        "mutually_exclusive": [], "parser_factory": False,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"learningos/requests/synth.{name}",
        "type": "object",
        "properties": properties or {},
        "required": [],
        "x-los-cli-command": cmd,
    }


def _synth_tree(tmp_path, operations):
    root = tmp_path / "synth-root"
    directory = root / "system/schema/requests"
    directory.mkdir(parents=True)
    for operation, doc in operations.items():
        (directory / f"{operation}.schema.json").write_text(
            json.dumps(doc), encoding="utf-8")
    return root


def _generated_parser(monkeypatch, root, order):
    from learning_os.adapters import cli_parser

    monkeypatch.setattr(cli_parser, "_repository_root", lambda: root)
    monkeypatch.setattr(cli_parser, "_SUBCOMMAND_ORDER", tuple(order))
    return cli_parser.build_parser()


def test_generated_parser_applies_nonempty_command_defaults(tmp_path,
                                                            monkeypatch):
    root = _synth_tree(tmp_path, {
        "synth.cmd": _synth_command(
            "synth-cmd", defaults={"custom_default": "VALUE"}),
    })
    parser = _generated_parser(monkeypatch, root, ["synth-cmd"])
    namespace = parser.parse_args(["synth-cmd"])
    assert namespace.custom_default == "VALUE"
    assert namespace.command == "synth-cmd"
    assert namespace.func.__name__ == "validate_command"


def test_generated_parser_rejects_duplicate_cli_bindings(tmp_path,
                                                         monkeypatch):
    root = _synth_tree(tmp_path, {
        "synth.one": _synth_command("synth-cmd"),
        "synth.two": _synth_command("synth-cmd"),
    })
    with pytest.raises(ValueError, match="duplicate CLI binding"):
        _generated_parser(monkeypatch, root, ["synth-cmd"])


def test_generated_parser_action_semantics_through_metadata(
        tmp_path, monkeypatch):
    properties = {
        "name": {"type": "string", "description": "positional",
                 "x-los-cli": _synth_cli("store", [], required=True)},
        "num": {"type": "integer", "description": "a number",
                "x-los-cli": _synth_cli("store", ["--num"], default=0,
                                        type="int")},
        "flag": {"type": "boolean", "description": "a flag",
                 "x-los-cli": _synth_cli("store_true", ["--flag"],
                                         default=False, nargs=0,
                                         const=True)},
        "nox": {"type": "boolean", "description": "a negated flag",
                "x-los-cli": _synth_cli("store_false", ["--nox"],
                                        default=True, nargs=0,
                                        const=False)},
        "item": {"type": "array", "description": "repeatable",
                 "x-los-cli": _synth_cli("append", ["--item"])},
        "tag": {"type": "array", "description": "extendable",
                "x-los-cli": _synth_cli("extend", ["--tag"], default=[],
                                        nargs="+")},
        "mode": {"type": "string", "description": "a const",
                 "x-los-cli": _synth_cli("store_const", ["--mode"],
                                         default="SLOW", const="FAST")},
        "add": {"type": "array", "description": "const appends",
                "x-los-cli": _synth_cli("append_const", ["--add"],
                                        default=[], const="X")},
        "verbose": {"type": "integer", "description": "counted",
                    "x-los-cli": _synth_cli("count", ["--verbose", "-v"])},
        "req": {"type": "string", "description": "required flag",
                "x-los-cli": _synth_cli("store", ["--req"], required=True)},
    }
    root = _synth_tree(tmp_path, {
        "synth.cmd": _synth_command("synth-cmd", properties=properties),
    })
    parser = _generated_parser(monkeypatch, root, ["synth-cmd"])
    namespace = parser.parse_args([
        "synth-cmd", "hello", "--req", "R", "--num", "3", "--flag",
        "--item", "a", "--item", "b", "--tag", "x", "y", "--tag", "z",
        "-vv", "--mode", "--add", "--add",
    ])
    assert namespace.name == "hello"
    assert namespace.num == 3
    assert namespace.flag is True
    assert namespace.nox is True
    assert namespace.item == ["a", "b"]
    assert namespace.tag == ["x", "y", "z"]
    assert namespace.mode == "FAST"
    assert namespace.add == ["X", "X"]
    assert namespace.verbose == 2
    assert namespace.req == "R"
    # Absent flags keep their metadata defaults.
    bare = parser.parse_args(["synth-cmd", "hello", "--req", "R"])
    assert bare.num == 0
    assert bare.flag is False
    assert bare.nox is True
    assert bare.item is None
    assert bare.tag == []
    assert bare.mode == "SLOW"
    assert bare.add == []
    assert bare.verbose is None
    # Required metadata still requires.
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["synth-cmd", "hello"])
    assert exc.value.code == 2


def test_production_bindings_and_baseline_stay_frozen(repo_root):
    import los
    from learning_os.adapters.cli_parser import _SUBCOMMAND_ORDER
    from learning_os.store.contracts.payloads import subparsers

    assert set(subparsers(los.build_parser())) == set(_SUBCOMMAND_ORDER)
    baseline = json.loads(
        (repo_root / "tests/architecture/cli-parity-baseline.json")
        .read_text(encoding="utf-8"))
    assert baseline["parser_class"] == "los._LosArgumentParser"
    assert len(baseline["subparsers"]) == 95
    corpus = json.loads(
        (repo_root / "tests/architecture/cli-parity-corpus.json")
        .read_text(encoding="utf-8"))
    assert len(corpus["cases"]) == 1781  # 1786 minus 5 retired mismatch-archive-probe entries


def test_parser_cache_observes_schema_edits_and_isolates_defaults(tmp_path, monkeypatch):
    import shutil

    from learning_os.adapters import cli_parser

    schemas = tmp_path / 'system/schema/requests'
    shutil.copytree(cli_parser._repository_root() / 'system/schema/requests', schemas)
    monkeypatch.setattr(cli_parser, '_repository_root', lambda: tmp_path)
    path = schemas / 'inspect.schema.json'
    original = json.loads(path.read_text())
    command = original['x-los-cli-command']['name']
    original['x-los-cli-command']['defaults']['cache_probe'] = {'nested': ['fresh']}
    path.write_text(json.dumps(original))
    from learning_os.store.contracts.payloads import subparsers
    first = subparsers(cli_parser.build_parser())[command]
    first.get_default('cache_probe')['nested'].append('caller mutation')
    second = subparsers(cli_parser.build_parser())[command]
    assert second.get_default('cache_probe') == {'nested': ['fresh']}
    changed = dict(original)
    changed['x-los-cli-command'] = dict(original['x-los-cli-command'], description='fresh schema')
    path.write_text(json.dumps(changed))
    parser = cli_parser.build_parser()
    assert subparsers(parser)[command].description == 'fresh schema'
    path.write_text('{broken JSON')
    with pytest.raises(json.JSONDecodeError):
        cli_parser.build_parser()


def test_phase3_parser_stat_cache_avoids_rereads_and_invalidates(tmp_path, monkeypatch):
    """Phase 3: _load_request_schemas skips 114 read_text() calls on stat-cache hits."""
    import shutil
    from pathlib import Path

    from learning_os.adapters import cli_parser

    schemas = tmp_path / "system/schema/requests"
    shutil.copytree(cli_parser._repository_root() / "system/schema/requests", schemas)
    monkeypatch.setattr(cli_parser, "_repository_root", lambda: tmp_path)
    cli_parser.clear_parser_caches()

    reads = {"count": 0}
    orig_read_text = Path.read_text

    def counted_read_text(self, *args, **kwargs):
        if self.parent == schemas and self.name.endswith(".schema.json"):
            reads["count"] += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted_read_text)
    cli_parser.build_parser(selected="status")
    assert reads["count"] > 50

    reads["count"] = 0
    cli_parser.build_parser(selected="capabilities")
    assert reads["count"] == 0

    # LOS_NO_CACHE=1 forces fresh reads.
    monkeypatch.setenv("LOS_NO_CACHE", "1")
    cli_parser.build_parser(selected="status")
    assert reads["count"] > 50
    monkeypatch.delenv("LOS_NO_CACHE")

    # Editing one schema invalidates stat cache immediately.
    reads["count"] = 0
    target = schemas / "inspect.schema.json"
    doc = json.loads(orig_read_text(target, encoding="utf-8"))
    doc["x-los-cli-command"]["description"] = "updated via phase3 test"
    target.write_text(json.dumps(doc), encoding="utf-8")
    p = cli_parser.build_parser(selected="inspect")
    assert reads["count"] > 50
    from learning_os.store.contracts.payloads import subparsers
    assert subparsers(p)["inspect"].description == "updated via phase3 test"
    cli_parser.clear_parser_caches()

