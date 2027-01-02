"""CLI parity: generated parser equals the old parser (PLAN D2, SPEC 10.7).

Also enforces ``system/contracts/cli-operations.yaml`` (SPEC 10.8).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import shlex
import sys
from pathlib import Path
from unittest import mock

import arch_cli_describe
import arch_surface
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CLI_OPS_PATH = ROOT / "system/contracts/cli-operations.yaml"

GATEWAY_TRANSPORTS = {
    "cli.capability": "learning_os.adapters.capability.cmd_capability",
    "cli.ui-capability": "learning_os.adapters.capability.cmd_ui_capability",
}
BASELINE_PATH = ROOT / "tests/architecture/cli-parity-baseline.json"
CORPUS_PATH = ROOT / "tests/architecture/cli-parity-corpus.json"
REQUESTS_DIR = ROOT / "system/schema/requests"

FIX = "Generated parser drifted from the recorded CLI surface (PLAN D2)."

# Stage 4C deliberately retires exactly these two authoring verbs. Preserve the
# old corpus bytes and keep parity for every remaining verb and argument.
RETIRED_PROJECT_COMMANDS = {"project-create", "project-update"}
RETIRED_G11_COMMANDS = {"path-attach", "path-note", "path-progress", "project-list"}
RETIRED_STEP6_COMMANDS = {"note-analysis-save", "material-context", "stage-note"}


def _retired_choice_text(text: str) -> str:
    text = text.replace("project-create,project-update,", "").replace(
        "'project-create', 'project-update', ", "").replace(
        "project-create, project-update, ", "")
    for verb in sorted(RETIRED_G11_COMMANDS | RETIRED_STEP6_COMMANDS):
        text = (text.replace(f", {verb},", ",").replace(f",{verb},", ",")
                .replace(f", '{verb}',", ",").replace(f"{verb},", "")
                .replace(f"'{verb}', ", "").replace(f"{verb}, ", ""))
    return text


def _without_stage6_choice(actual: dict) -> dict:
    """Only the approved added verbs are absent from frozen historical errors."""
    actual = copy.deepcopy(actual)
    for key, value in actual.get("error", {}).items():
        if isinstance(value, str) and ("usage: los" in value or "choose from" in value):
            actual["error"][key] = (
                actual["error"][key]
                .replace("\n           [--as-of DATE_OR_RECEIPT]", "")
                .replace(" [--as-of DATE_OR_RECEIPT]", "")
            )
            for verb in ("study-sequence", "material-search", "material-study-span",
                         "material-card-settle", "material-cards", "material-card", "page-card",
                         "remember", "private-overview",
                         "workspace-complete",
                         "module-status-update", "ai-action-apply-preview",
                         "unit-map-import-preview", "practice-context",
                         "practice-verification-record", "materials-manifest-sync",
                         "ui-capability", "concept-create", "concept-topics-revise",
                         "source-topics-revise", "research-capture",
                         "research-search", "research-context", "research-inspect",
                         "research-recover", "claim-check", "claim-review-record", "study-save",
                         "study-take-back", "study-kept", "understood-set"):
                actual["error"][key] = (
                    actual["error"][key]
                    .replace(f",{verb}", "")
                    .replace(f", '{verb}'", "")
                    .replace(f", {verb}", "")
                )
    return actual


def _current_recorded_errors(recorded: dict) -> dict:
    recorded = copy.deepcopy(recorded)
    if "error" in recorded:
        for key, value in recorded["error"].items():
            if isinstance(value, str):
                recorded["error"][key] = _retired_choice_text(value)
    return recorded


def _retired_command(argv: list[str]) -> str | None:
    retired = RETIRED_PROJECT_COMMANDS | RETIRED_G11_COMMANDS | RETIRED_STEP6_COMMANDS
    return next((value for value in argv if value in retired), None)


def _assert_retired_refusal(actual: dict, command: str) -> None:
    assert actual.get("error", {}).get("exit") == 2
    assert f"invalid choice: '{command}'" in actual["error"]["stderr"]



def test_cli_operations_lists_every_cli_primary():
    from learning_os.store.contracts.capability_catalog import (
        load_capability_catalog,
    )

    data = yaml.safe_load(CLI_OPS_PATH.read_text(encoding="utf-8"))
    assert data.get("schema") == 1
    operations = data.get("operations", {})
    catalog = load_capability_catalog(ROOT)
    # Queries without their own cli_command remain owned by cli-operations;
    # the verb catalogue uses the same explicit declaration boundary.
    catalog_commands = {
        row["cli_command"]
        for section in ("queries", "commands", "internal_commands", "private_commands")
        for row in catalog.get(section, {}).values()
        if row.get("cli_command")
    }
    expected_cli_primaries = {
        path.name[:-len(".schema.json")]
        for path in REQUESTS_DIR.glob("*.schema.json")
        if json.loads(path.read_text(encoding="utf-8"))[
            "x-los-cli-command"]["name"] not in catalog_commands
    }
    assert set(operations) == expected_cli_primaries, (
        f"missing={sorted(expected_cli_primaries - set(operations))} "
        f"extra={sorted(set(operations) - expected_cli_primaries)}"
    )
    for name, entry in sorted(operations.items()):
        command = entry.get("cli_command")
        assert isinstance(command, str) and command, name
        if name in GATEWAY_TRANSPORTS:
            assert _handler_for_subcommand(command) == GATEWAY_TRANSPORTS[name]
        else:
            assert _handler_for_subcommand(command) == "learning_os.adapters.cli.invoke:" + name
            assert not name.startswith("cli."), name
        assert entry.get("kind") in {"query", "command", "porcelain", "tool"}, name


def test_load_cli_operations_rejects_invalid_and_unknown_capabilities(tmp_path: Path):
    """#39b: load_cli_operations rejects non-string and undeclared capabilities."""
    import shutil

    from repo_builders import copy_real_contracts

    from learning_os.store.contracts.cli_operations import (
        CliOperationsError,
        load_cli_operations,
    )

    copy_real_contracts(ROOT, tmp_path)
    shutil.copytree(ROOT / "system/schema", tmp_path / "system/schema", dirs_exist_ok=True)
    contracts = tmp_path / "system/contracts"

    bad_type = {
        "schema": 1,
        "operations": {
            "goal.decide": {
                "cli_command": "goal",
                "kind": "command",
                "capability": ["goal.decision.record"],
            }
        },
    }
    (contracts / "cli-operations.yaml").write_text(
        yaml.safe_dump(bad_type, sort_keys=False), encoding="utf-8"
    )
    with pytest.raises(CliOperationsError, match="invalid capability"):
        load_cli_operations(tmp_path)

    unknown = {
        "schema": 1,
        "operations": {
            "goal.decide": {
                "cli_command": "goal",
                "kind": "command",
                "capability": "capability.does.not.exist",
            }
        },
    }
    (contracts / "cli-operations.yaml").write_text(
        yaml.safe_dump(unknown, sort_keys=False), encoding="utf-8"
    )
    with pytest.raises(CliOperationsError, match="unknown capability"):
        load_cli_operations(tmp_path)


def _handler_for_subcommand(subcommand: str) -> str | None:
    for path in REQUESTS_DIR.glob("*.schema.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        cmd = data.get("x-los-cli-command")
        if cmd is not None and cmd.get("name") == subcommand:
            handler = cmd.get("handler", "")
            return handler if isinstance(handler, str) else None
    return None


def test_the_declared_kind_is_the_kind_the_runtime_gives_the_command():
    """One kind per command, and it is the kind the runtime gives it.

    Nine operations declared one kind in the operation contract and ran under
    another: a read declared as a tool took no lock, and a plan edit declared
    as porcelain took the exclusive lock while the runtime took the shared
    one. Nothing compared them, so the contract and the behaviour disagreed
    quietly.
    """
    from learning_os.app.handlers import load_all
    from learning_os.app.registry import REGISTRY

    load_all()
    from learning_os.store.contracts.verb_catalogue import build_verb_catalogue

    catalogue = build_verb_catalogue(ROOT)
    for row in catalogue.verbs:
        operation = REGISTRY.get(row.operation)
        if operation is None:
            # Gateway transports dispatch sealed envelopes outside the registry.
            assert row.operation in GATEWAY_TRANSPORTS, row.operation
            continue
        assert row.kind == operation.kind, (
            f"{row.verb} declares kind {row.kind!r} and runs as "
            f"{operation.kind!r}")


# Approved B2 internal binding relocation. These five commands were lock-free
# tools before their duplicate registrations merged into canonical queries.
CLI_TOOL_BINDINGS = {
    "backup.manifest", "health.report", "legacy.archive.inspect",
    "legacy.archive.status", "masters-planning.dashboard",
}


def _normalize_registered_namespace(recorded: dict, handler: str) -> dict:
    """Amendment (u) item 2: baseline namespace for a converted subcommand."""
    prefix = "learning_os.adapters.cli.invoke:"
    assert handler.startswith(prefix), handler
    operation = handler[len(prefix):]
    normalized = dict(recorded)
    normalized["func"] = "learning_os.adapters.cli.invoke"
    normalized["_operation"] = operation
    if operation in {"repository.validate", "projection.generate"}:
        normalized["json"] = False
    if operation in CLI_TOOL_BINDINGS:
        normalized["_operation_kind"] = "tool"
    return normalized


def _normalize_registered_defaults(baseline_defaults: dict, handler: str) -> dict:
    prefix = "learning_os.adapters.cli.invoke:"
    assert handler.startswith(prefix), handler
    operation = handler[len(prefix):]
    normalized = dict(baseline_defaults)
    normalized["func"] = "learning_os.adapters.cli.invoke"
    normalized["_operation"] = repr(operation)
    if operation in CLI_TOOL_BINDINGS:
        normalized["_operation_kind"] = repr("tool")
    return normalized


#: SPEC (bf) item 1, generalized by (bi) item 6: (subcommand, dest)
#: pairs whose baseline help (None: the placeholder suppresses help)
#: normalizes to the live request-schema description, as (u) item 2
#: does for handler bindings. Pilot pairs first, then the wave 1 and
#: final-wave authorized description pointers, one entry per operation.
BF_HELP_PAIRS: dict[str, set[str]] = {
    "route-patch": {"unit_id", "route_id", "changes", "check",
                    "expected_snapshot"},
    "stage-progress": {"unit_id", "stage_id", "status",
                       "expected_snapshot"},
    "ai-action-apply-delivery": {"delivery_id", "expected_snapshot"},
    "inspect": {"id"},
    "ai-action-append-slices": {"request_id", "route_id",
                                "expected_snapshot"},
    "ai-action-import-delivery": {"path"},
    "ai-action-prepare": {"action_id", "target_kind", "target_id",
                          "provider", "expected_snapshot"},
    "ai-action-status": {"request_id"},
    "ai-action-validate-delivery": {"delivery_id"},
    "detour-create": {"unit_id", "stage_id", "title", "classification",
                      "expected_snapshot"},
    "detour-resolve": {"unit_id", "detour_id", "resolution",
                       "expected_snapshot"},
    "ability-observation-append": {"workspace", "ability", "activity",
                                   "result", "assistance", "condition",
                                   "evidence_tag", "condition_not_met",
                                   "supersedes", "expected_snapshot"},
    "observation-append": {"workspace", "requirement", "activity",
                           "result", "assistance", "tags", "context",
                           "expected_snapshot"},
    "stage-result": {"workspace", "unit", "stage", "activity", "result",
                     "assistance", "expected_snapshot"},
    "note-evidence": {"note_id", "evidence_type", "expected_snapshot"},
    "note-revise": {"note_id", "approve", "expected_snapshot"},
    "source-feedback": {"unit_id", "stage_id", "source_id", "feedback",
                        "note", "expected_snapshot"},
    "stage-attach": {"unit_id", "stage_id", "label",
                     "expected_snapshot"},
    "unit-note": {"unit_id", "title", "text", "expected_snapshot"},
    "unit-source-selection": {"unit_id", "source_id", "locator",
                              "action", "purpose", "expected_snapshot"},
    "ability-candidate-append": {"carries", "changes", "condition",
                                 "expected_snapshot", "from_ability", "kind",
                                 "source_ref", "to_ability"},
    "ability-context": {"expected_snapshot", "limit"},
    "atlas-question-save": {"expected_snapshot", "question"},
    "atlas-context": {"concept_id", "expected_snapshot"},
    "backup-manifest": {"materials_root", "ui_root"},
    "backup-verify": {"manifest", "restored_core", "restored_materials",
                      "restored_ui"},
    "bootstrap": {"expected_snapshot", "limit", "offset"},
    "goal": {"close", "defer", "reject"},
    "inbox-read": {"expected_snapshot"},
    "legacy-archive-inspect": {"allowlist", "archive_root"},
    "masters-planning-dashboard": {"confirm_masters_planning"},
    "module-list": {"program_id", "status"},
    "note-read": {"expected_snapshot", "note_id"},
    "observe": {"activity", "assistance", "result", "tags"},
    "plan-edit-context": {"expected_snapshot", "unit_id"},
    "plan-template": {"module_id", "profile", "title", "unit_id"},
    "related": {"id"},
    "runtime-session": {"context_json", "event", "expected_snapshot",
                        "requirement"},
    "search": {"expected_snapshot", "limit", "offset"},
    "unit-list": {"component_id", "expected_snapshot", "limit", "module_id",
                  "offset", "status"},
    "collection-entry-revise": {"approve", "expected_snapshot", "record"},
    "concept-relations-change": {"change", "expected_snapshot"},
    "coordination-section-revise": {"expected_snapshot", "section"},
    "garden-seed-create": {"expected_snapshot"},
    "inbox-resolve": {"expected_snapshot"},
    "legacy-archive-lock-publish": {"approve", "expected_snapshot", "record"},
    "masters-planning-catalog-update": {"approve", "expected_snapshot",
                                        "record"},
    "masters-planning-comparison-publish": {"approve", "candidate_module_id",
                                            "expected_snapshot", "record"},
    "material-span": {"expected_snapshot", "extract", "route_id", "unit_id"},
    "module-attempt": {"expected_snapshot", "module_id"},
    "module-materials-compact": {"check", "expected_snapshot", "module_id"},
    "module-sitting": {"expected_snapshot", "module_id"},
    "note-analysis-save-batch": {"expected_snapshot"},
    "note-create": {"expected_snapshot", "note"},
    "shelving-apply": {"approve", "expected_snapshot", "selected", "unit_id"},
    "shelving-prepare": {"expected_snapshot", "summary", "unit_id"},
    "source-intake": {"approve", "expected_snapshot", "record"},
    "source-revise": {"approve", "expected_snapshot", "record"},
    "unit-map-import": {"expected_snapshot", "unit_id"},
    "unit-material-synthesis-publish": {"approve", "check",
                                        "expected_snapshot", "record",
                                        "unit_id"},
    "workspace-next-action": {"expected_snapshot", "workspace_id"},
}

#: The request-schema operation behind each normalized subcommand.
_BF_HELP_OPERATIONS: dict[str, str] = {
    "route-patch": "route.patch",
    "stage-progress": "stage.progress.update",
    "ai-action-apply-delivery": "ai-action.delivery.apply",
    "inspect": "inspect",
    "ai-action-append-slices": "ai-action.append-slices",
    "ai-action-import-delivery": "ai-action.delivery.import",
    "ai-action-prepare": "ai-action.prepare",
    "ai-action-status": "ai-action.status",
    "ai-action-validate-delivery": "ai-action.delivery.validate",
    "detour-create": "detour.create",
    "detour-resolve": "detour.resolve",
    "ability-observation-append": "learner.ability-observation.append",
    "observation-append": "learner.observation.append",
    "stage-result": "learner.stage-result.append",
    "note-evidence": "note.evidence.add",
    "note-revise": "note.revise",
    "source-feedback": "source.feedback.record",
    "stage-attach": "stage.attachment.add",
    "unit-note": "unit.note.append",
    "unit-source-selection": "unit.source-selection.set",
    "ability-candidate-append": "ability.candidate.append",
    "ability-context": "ability.context",
    "atlas-question-save": "atlas.question.save",
    "atlas-context": "atlas.context",
    "backup-manifest": "backup.manifest",
    "backup-verify": "backup.verify",
    "bootstrap": "operator.bootstrap",
    "goal": "goal.decide",
    "inbox-read": "inbox.content",
    "legacy-archive-inspect": "legacy.archive.inspect",
    "masters-planning-dashboard": "masters-planning.dashboard",
    "module-list": "module.list",
    "note-read": "note.content",
    "observe": "learner.observe",
    "plan-edit-context": "plan.edit-context",
    "plan-template": "plan.template",
    "related": "related.read",
    "runtime-session": "runtime.session",
    "search": "note.search",
    "unit-list": "unit.list",
    "collection-entry-revise": "collection.entry.revise",
    "concept-relations-change": "concept.relations.change",
    "coordination-section-revise": "coordination.section.revise",
    "garden-seed-create": "garden.seed.create",
    "inbox-resolve": "inbox.resolve",
    "legacy-archive-lock-publish": "legacy.archive.lock.publish",
    "masters-planning-catalog-update": "masters-planning.catalog.update",
    "masters-planning-comparison-publish": "masters-planning.comparison.publish",
    "material-span": "material.span",
    "module-attempt": "module.attempt.record",
    "module-materials-compact": "module.materials.compact",
    "module-sitting": "module.sitting.update",
    "note-analysis-save-batch": "note.analysis.save_batch",
    "note-create": "note.create",
    "shelving-apply": "review.apply",
    "shelving-prepare": "review.prepare",
    "source-intake": "source.intake.record",
    "source-revise": "source.record.revise",
    "unit-map-import": "unit.map.import",
    "unit-material-synthesis-publish": "unit.material-synthesis.publish",
    "workspace-next-action": "workspace.next-action.update",
}


def _normalize_bf_help(expected: dict) -> dict:
    """Baseline help at exactly the (bf) pairs becomes the live text.

    The baseline value at each listed pair must be None — the help the
    placeholder produced — before the live description is substituted.
    """
    normalized = copy.deepcopy(expected)
    for subcommand, dests in BF_HELP_PAIRS.items():
        operation = _BF_HELP_OPERATIONS[subcommand]
        doc = json.loads((REQUESTS_DIR / f"{operation}.schema.json")
                         .read_text(encoding="utf-8"))
        assert doc["x-los-cli-command"]["name"] == subcommand, subcommand
        properties = doc.get("properties", {})
        for action in normalized["subparsers"][subcommand]["actions"]:
            if action["dest"] in dests:
                assert action["help"] is None, (
                    subcommand, action["dest"], action["help"])
                action["help"] = properties[action["dest"]]["description"]
    return normalized


def test_registered_normalization_with_synthetic_handler():
    # No production registration exists in S12; prove the future rule.
    handler = "learning_os.adapters.cli.invoke:inspect"
    recorded = {"func": "learning_os.commands.query.cmd_inspect", "id": "X"}
    normalized = _normalize_registered_namespace(recorded, handler)
    assert normalized["func"] == "learning_os.adapters.cli.invoke"
    assert normalized["_operation"] == "inspect"
    assert normalized["id"] == "X"
    defaults = {"func": "learning_os.commands.query.cmd_inspect"}
    normalized_defaults = _normalize_registered_defaults(defaults, handler)
    assert normalized_defaults["func"] == "learning_os.adapters.cli.invoke"
    assert normalized_defaults["_operation"] == repr("inspect")


def _normalize_describe(doc: dict) -> dict:
    normalized = copy.deepcopy(doc)
    # The moved parser class keeps its code but not its module.
    if normalized["parser_class"] == "learning_os.adapters.cli_parser._LosArgumentParser":
        normalized["parser_class"] = "los._LosArgumentParser"
    for sub in normalized.get("subparsers", {}).values():
        defaults = sub.get("defaults", {})
        if defaults.get("_parser_factory") == "learning_os.adapters.cli_parser.build_parser":
            defaults["_parser_factory"] = "los.build_parser"
    return normalized


def test_only_the_documented_relocation_normalizes():
    """SPEC (ap): arbitrary class/factory changes fail the real comparison."""
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    expected = _normalize_describe(baseline)
    # Positive control: the exact relocation maps onto the old bytes.
    moved = copy.deepcopy(baseline)
    moved["parser_class"] = (
        "learning_os.adapters.cli_parser._LosArgumentParser")
    for sub in moved["subparsers"].values():
        if "_parser_factory" in sub.get("defaults", {}):
            sub["defaults"]["_parser_factory"] = (
                "learning_os.adapters.cli_parser.build_parser")
    assert _normalize_describe(moved) == expected
    # Arbitrary changes survive normalization, so the comparison fails.
    for parser_class in ("argparse.ArgumentParser",
                         "learning_os.adapters.cli_parser.Parser",
                         "los.ArgumentParser"):
        wrong = copy.deepcopy(baseline)
        wrong["parser_class"] = parser_class
        assert _normalize_describe(wrong)["parser_class"] == parser_class
        assert _normalize_describe(wrong) != expected
    name = next(iter(baseline["subparsers"]))
    for factory in ("other.build_parser",
                    "learning_os.adapters.cli_parser.build_parser2",
                    "x.learning_os.adapters.cli_parser.build_parser"):
        wrong = copy.deepcopy(baseline)
        wrong["subparsers"][name].setdefault("defaults", {})[
            "_parser_factory"] = factory
        normalized = _normalize_describe(wrong)
        assert normalized["subparsers"][name]["defaults"][
            "_parser_factory"] == factory
        assert normalized != expected


def test_namespace_normalization_accepts_only_the_exact_factory():
    assert _normalize_namespace(
        {"_parser_factory":
         "learning_os.adapters.cli_parser.build_parser"}) == \
        {"_parser_factory": "los.build_parser"}
    # The old bytes and anything else pass through untouched.
    for factory in ("los.build_parser", "other.build_parser",
                    "learning_os.adapters.cli_parser.build_parser2"):
        assert _normalize_namespace(
            {"command": "inspect",
             "_parser_factory": factory}) == {
                 "command": "inspect", "_parser_factory": factory}


def test_registered_normalization_with_invoke_binding_and_root_options(
        tmp_path, monkeypatch):
    """Future (u) rule against an actual synthetic invoke binding.

    Root options precede the subcommand, so the first non-dash token is
    the root value, not the subcommand: selection must use the recorded
    namespace's ``command``. Every unrelated value is kept.
    """
    directory = tmp_path / "requests"
    directory.mkdir()
    (directory / "inspect.schema.json").write_text(json.dumps({
        "x-los-cli-command": {
            "name": "inspect",
            "handler": "learning_os.adapters.cli.invoke:inspect",
        },
    }), encoding="utf-8")
    monkeypatch.setattr("test_arch_cli_parity.REQUESTS_DIR", directory)
    argv = ["--root", "/tmp/x", "inspect", "note-demo"]
    recorded = {"namespace": {
        "command": "inspect", "id": "note-demo",
        "func": "learning_os.commands.query.cmd_inspect",
        "_parser_factory": "los.build_parser", "root": "/tmp/x",
    }}
    naive_first_token = next(
        token for token in argv if not token.startswith("-"))
    assert naive_first_token == "/tmp/x"
    subcommand = recorded.get("namespace", {}).get("command")
    assert subcommand == "inspect"
    handler = _handler_for_subcommand(subcommand)
    assert handler == "learning_os.adapters.cli.invoke:inspect"
    normalized = _normalize_registered_namespace(
        _normalize_namespace(recorded["namespace"]), handler)
    assert normalized == {
        "command": "inspect", "id": "note-demo",
        "func": "learning_os.adapters.cli.invoke",
        "_operation": "inspect",
        "_parser_factory": "los.build_parser", "root": "/tmp/x",
    }
    normalized_defaults = _normalize_registered_defaults(
        {"func": "learning_os.commands.query.cmd_inspect",
         "_parser_factory": "los.build_parser"}, handler)
    assert normalized_defaults == {
        "func": "learning_os.adapters.cli.invoke",
        "_operation": repr("inspect"),
        "_parser_factory": "los.build_parser",
    }


def _normalize_q4_help(expected: dict) -> None:
    for path in REQUESTS_DIR.glob("*.schema.json"):
        schema = json.loads(path.read_text())
        cmd = schema.get("x-los-cli-command")
        if not cmd or cmd["name"] not in expected["subparsers"]:
            continue
        sub = expected["subparsers"][cmd["name"]]
        sub["description"] = cmd["description"]
        example = "Example  los " + shlex.join(schema["x-los-help"]["example"])
        sub["epilog"] = " ".join(filter(None, (sub["epilog"], example)))


def test_all_q4_examples_parse_and_match_command():
    import los

    parser = los.build_parser()
    seen = set()
    for path in REQUESTS_DIR.glob("*.schema.json"):
        schema = json.loads(path.read_text())
        cmd = schema.get("x-los-cli-command")
        if cmd:
            assert cmd["description"] and schema["x-los-help"]["category"]
            example = schema["x-los-help"]["example"]
            assert parser.parse_args(example).command == cmd["name"]
            seen.add(cmd["name"])
    assert len(seen) == 117


def test_generated_parser_matches_baseline_structure():
    import los

    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    live = _normalize_describe(arch_cli_describe.describe(los.build_parser()))
    expected = _normalize_describe(baseline)
    for added in ("study-sequence", "material-search", "material-study-span",
                  "material-card-settle", "material-card", "material-cards", "page-card",
                  "remember", "private-overview",
                  "workspace-complete",
                  "module-status-update", "ai-action-apply-preview",
                  "unit-map-import-preview", "practice-context",
                  "practice-verification-record", "materials-manifest-sync",
                  "ui-capability", "concept-create", "concept-topics-revise",
                  "source-topics-revise", "research-capture",
                  "research-search", "research-context", "research-inspect",
                  "research-recover", "claim-check", "claim-review-record", "study-save",
                         "study-take-back", "study-kept", "understood-set"):
        assert added in live["subparsers"]
        live["order"].remove(added)
        live["subparsers"].pop(added)
    retired = RETIRED_PROJECT_COMMANDS | RETIRED_G11_COMMANDS | RETIRED_STEP6_COMMANDS
    expected["order"] = [name for name in expected["order"] if name not in retired]
    for name in retired:
        expected["subparsers"].pop(name, None)
    # Future registered subcommands (none yet) normalize per (u) item 2.
    for name, sub in expected.get("subparsers", {}).items():
        handler = _handler_for_subcommand(name)
        if handler is not None and handler.startswith(
                "learning_os.adapters.cli.invoke:"):
            sub["defaults"] = _normalize_registered_defaults(
                sub.get("defaults", {}), handler)
    # SPEC (bf) item 1: pilot descriptions became argparse help.
    expected = _normalize_bf_help(expected)
    # B1 adds the same pre-existing JSON transport flag to the former tools.
    json_action = next(action for action in baseline["subparsers"]["health-report"]["actions"] if action["dest"] == "json")
    for command in ("validate", "generate"):
        expected["subparsers"][command]["actions"].append(copy.deepcopy(json_action))
    # F5a adds bounded paging options to `related` (same shape as `unit-list`).
    related_schema = json.loads(
        (BASELINE_PATH.parents[2] / "system" / "schema" / "requests" / "related.read.schema.json")
        .read_text(encoding="utf-8")
    )
    unit_window_actions = copy.deepcopy(baseline["subparsers"]["unit-list"]["actions"][-3:])
    for window_action in unit_window_actions:
        window_action["help"] = related_schema["properties"][window_action["dest"]]["description"]
    expected["subparsers"]["related"]["actions"].extend(unit_window_actions)
    # R07 adds explicit degraded-backup opt-out `--skip-plugin-state` to `backup-manifest`.
    backup_schema = json.loads(
        (BASELINE_PATH.parents[2] / "system" / "schema" / "requests" / "backup.manifest.schema.json")
        .read_text(encoding="utf-8")
    )
    backup_actions = expected["subparsers"]["backup-manifest"]["actions"]
    skip_action = copy.deepcopy(next(a for a in backup_actions if a["dest"] == "stdout"))
    skip_action["option_strings"] = ["--skip-plugin-state"]
    skip_action["dest"] = "skip_plugin_state"
    skip_action["help"] = backup_schema["properties"]["skip_plugin_state"]["description"]
    json_idx = next(i for i, a in enumerate(backup_actions) if a["dest"] == "json")
    backup_actions.insert(json_idx, skip_action)
    # R2 adds a read-only layout flag to the material form of material-span.
    material_actions = expected["subparsers"]["material-span"]["actions"]
    extract_idx = next(i for i, a in enumerate(material_actions) if a["dest"] == "extract")
    layout_action = copy.deepcopy(material_actions[extract_idx])
    span_schema = json.loads((REQUESTS_DIR / "material.span.schema.json").read_text(encoding="utf-8"))
    layout_action.update(option_strings=["--layout"], dest="layout",
                         help=span_schema["properties"]["layout"]["description"])
    material_actions.insert(extract_idx + 1, layout_action)
    picture_action = copy.deepcopy(layout_action)
    picture_action.update(option_strings=["--picture"], dest="picture",
                          help=span_schema["properties"]["picture"]["description"])
    material_actions.insert(extract_idx + 2, picture_action)
    compact_action = copy.deepcopy(material_actions[extract_idx])
    compact_action.update(option_strings=["--compact"], dest="compact",
                          help=span_schema["properties"]["compact"]["description"])
    material_actions.insert(extract_idx + 3, compact_action)
    # Step 1 (1.1): --text (reply) on inspect, material-span, resume; --lecture on inspect.
    inspect_schema = json.loads((REQUESTS_DIR / "inspect.schema.json").read_text(encoding="utf-8"))
    resume_schema = json.loads((REQUESTS_DIR / "resume.read.schema.json").read_text(encoding="utf-8"))
    text_action = {
        "option_strings": ["--text"], "dest": "reply", "nargs": 0,
        "const_repr": "'text'", "default_repr": "None", "type": None,
        "choices": None, "required": False, "metavar": None,
        "action": "store_const",
        "help": inspect_schema["properties"]["reply"]["description"],
    }
    lecture_action = {
        "option_strings": ["--lecture"], "dest": "lecture", "nargs": None,
        "const_repr": "None", "default_repr": "None", "type": None,
        "choices": None, "required": False, "metavar": "UNIT_ID",
        "action": "store",
        "help": inspect_schema["properties"]["lecture"]["description"],
    }
    expected["subparsers"]["inspect"]["actions"].extend([
        copy.deepcopy(text_action),
        copy.deepcopy(lecture_action),
    ])
    material_actions.append({
        **copy.deepcopy(text_action),
        "help": span_schema["properties"]["reply"]["description"],
    })
    expected["subparsers"]["resume"]["actions"].append({
        **copy.deepcopy(text_action),
        "help": resume_schema["properties"]["reply"]["description"],
    })
    # Cognitive I/O Phase 1: additive --projection agent flags on dossier and search.
    dossier_schema = json.loads((REQUESTS_DIR / "dossier.read.schema.json").read_text(encoding="utf-8"))
    search_schema = json.loads((REQUESTS_DIR / "note.search.schema.json").read_text(encoding="utf-8"))
    expected["subparsers"]["dossier"]["actions"].extend([
        {
            "option_strings": ["--projection"], "dest": "projection", "nargs": None,
            "const_repr": "None", "default_repr": "'full'", "type": None,
            "choices": ["full", "agent"], "required": False, "metavar": None,
            "action": "store",
            "help": dossier_schema["properties"]["projection"]["description"],
        },
        {
            "option_strings": ["--include-evidence"], "dest": "include_evidence", "nargs": 0,
            "const_repr": "True", "default_repr": "False", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store_true",
            "help": dossier_schema["properties"]["include_evidence"]["description"],
        },
        {
            "option_strings": ["--include-source-map"], "dest": "include_source_map", "nargs": 0,
            "const_repr": "True", "default_repr": "False", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store_true",
            "help": dossier_schema["properties"]["include_source_map"]["description"],
        },
    ])
    expected["subparsers"]["search"]["actions"].append({
        "option_strings": ["--projection"], "dest": "projection", "nargs": None,
        "const_repr": "None", "default_repr": "'full'", "type": None,
        "choices": ["full", "agent"], "required": False, "metavar": None,
        "action": "store",
        "help": search_schema["properties"]["projection"]["description"],
    })
    # Cognitive I/O Phase 3: additive section-selective & agent-projection flags on note-read.
    note_read_schema = json.loads((REQUESTS_DIR / "note.content.schema.json").read_text(encoding="utf-8"))
    expected["subparsers"]["note-read"]["actions"].extend([
        {
            "option_strings": ["--toc"], "dest": "toc", "nargs": 0,
            "const_repr": "True", "default_repr": "False", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store_true",
            "help": note_read_schema["properties"]["toc"]["description"],
        },
        {
            "option_strings": ["--section"], "dest": "section", "nargs": None,
            "const_repr": "None", "default_repr": "None", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store",
            "help": note_read_schema["properties"]["section"]["description"],
        },
        {
            "option_strings": ["--query"], "dest": "query", "nargs": None,
            "const_repr": "None", "default_repr": "None", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store",
            "help": note_read_schema["properties"]["query"]["description"],
        },
        {
            "option_strings": ["--context-sections"], "dest": "context_sections", "nargs": None,
            "const_repr": "None", "default_repr": "0", "type": "int",
            "choices": None, "required": False, "metavar": None,
            "action": "store",
            "help": note_read_schema["properties"]["context_sections"]["description"],
        },
        {
            "option_strings": ["--omit-frontmatter"], "dest": "omit_frontmatter", "nargs": 0,
            "const_repr": "True", "default_repr": "False", "type": None,
            "choices": None, "required": False, "metavar": None,
            "action": "store_true",
            "help": note_read_schema["properties"]["omit_frontmatter"]["description"],
        },
        {
            "option_strings": ["--projection"], "dest": "projection", "nargs": None,
            "const_repr": "None", "default_repr": "'full'", "type": None,
            "choices": ["full", "agent"], "required": False, "metavar": None,
            "action": "store",
            "help": note_read_schema["properties"]["projection"]["description"],
        },
    ])
    # ADR-034: these five answer in readable text. --json is the way to the
    # record, note-read and search take --text too, and search leaves an
    # unset limit to the form of the reply.
    for name in ("inspect", "material-span", "note-read", "resume", "search"):
        next(action for action in expected["subparsers"][name]["actions"]
             if action["dest"] == "json")["help"] = arch_surface.READABLE_JSON_HELP
    for name, schema in (("note-read", note_read_schema), ("search", search_schema)):
        expected["subparsers"][name]["actions"].append({
            **copy.deepcopy(text_action),
            "help": schema["properties"]["reply"]["description"],
        })
    next(action for action in expected["subparsers"]["search"]["actions"]
         if action["dest"] == "limit")["default_repr"] = "None"
    # H4: root-level read-only --as-of flag.
    expected["root_options"].append({
        "option_strings": ["--as-of"],
        "dest": "as_of",
        "nargs": None,
        "const_repr": "None",
        "default_repr": "None",
        "type": None,
        "choices": None,
        "required": False,
        "metavar": "DATE_OR_RECEIPT",
        "action": "store",
        "help": (
            "read-only historical lookup at a date (YYYY-MM-DD), "
            "ISO timestamp, or committed receipt ID (transaction-...)"
        ),
    })
    _normalize_q4_help(expected)
    assert live["order"] == expected["order"], f"{FIX} order"
    assert live["parser_class"] == expected["parser_class"]
    assert live["prog"] == expected["prog"], f"{FIX} prog"
    assert live["description"] == expected["description"], f"{FIX} description"
    assert live["formatter_class"] == expected["formatter_class"], f"{FIX} formatter"
    assert live["root_options"] == expected["root_options"], f"{FIX} root options"
    assert set(live["subparsers"]) == set(expected["subparsers"]), f"{FIX} subcommands"
    for name in expected["order"]:
        assert live["subparsers"][name] == expected["subparsers"][name], \
            f"{FIX} subcommand {name}"


def test_bf_help_normalization_touches_only_the_listed_pairs():
    """A help change anywhere else still fails the gate (SPEC (bf) 1)."""
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    normalized = _normalize_bf_help(baseline)
    changed = []
    for subcommand, sub in baseline["subparsers"].items():
        live_doc = None
        if subcommand in BF_HELP_PAIRS:
            operation = _BF_HELP_OPERATIONS[subcommand]
            live_doc = json.loads(
                (REQUESTS_DIR / f"{operation}.schema.json")
                .read_text(encoding="utf-8"))
        norm_actions = normalized["subparsers"][subcommand]["actions"]
        for base_action, norm_action in zip(sub["actions"], norm_actions,
                                                 strict=True):
            listed = (subcommand in BF_HELP_PAIRS
                      and base_action["dest"] in BF_HELP_PAIRS[subcommand])
            if listed:
                want = live_doc["properties"][base_action["dest"]][
                    "description"]
                assert norm_action["help"] == want, (
                    subcommand, base_action["dest"])
                assert norm_action["help"] != base_action["help"], (
                    subcommand, base_action["dest"])
                rest_base = {k: v for k, v in base_action.items()
                             if k != "help"}
                rest_norm = {k: v for k, v in norm_action.items()
                             if k != "help"}
                assert rest_norm == rest_base, (
                    subcommand, base_action["dest"])
                changed.append((subcommand, base_action["dest"]))
            else:
                assert norm_action == base_action, (
                    subcommand, base_action["dest"])
    assert sorted(changed) == sorted(
        (sub, dest) for sub, dests in BF_HELP_PAIRS.items()
        for dest in dests), changed
    assert len(changed) == 12 + 83 + 122 - 3 - 9 - 2 - 3 - 4, changed  # minus 9 G11 + 9 Step 6.1 retired pairs
    # Control: a baseline whose listed help is already a real string —
    # not the placeholder's None — must fail normalization.
    poisoned = copy.deepcopy(baseline)
    poisoned["subparsers"]["inspect"]["actions"] = [
        dict(action, help="a real help string")
        if action["dest"] == "id" else action
        for action in poisoned["subparsers"]["inspect"]["actions"]]
    with pytest.raises(AssertionError):
        _normalize_bf_help(poisoned)


def _normalize_namespace(namespace: dict) -> dict:
    normalized = dict(namespace)
    for key, value in list(normalized.items()):
        if key == "_parser_factory" and value == "learning_os.adapters.cli_parser.build_parser":
            normalized[key] = "los.build_parser"
    return normalized


def _run(parser, argv: list[str]) -> dict:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with mock.patch.object(sys, "argv", ["los", *argv]):
        with contextlib.redirect_stdout(stdout_buf), \
                contextlib.redirect_stderr(stderr_buf):
            try:
                namespace = parser.parse_args(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
                stderr = stderr_buf.getvalue()
                first = stderr.strip().splitlines()[0] if stderr.strip() else ""
                return {"error": {"exit": code, "first_line": first,
                                  "stderr": stderr},
                        "stdout": stdout_buf.getvalue()}
    data = dict(vars(namespace))
    for key, value in list(data.items()):
        if callable(value):
            module = getattr(value, "__module__", "") or ""
            qualname = getattr(value, "__qualname__", "") \
                or getattr(value, "__name__", "")
            data[key] = f"{module}.{qualname}" if module else str(qualname)
    return {"namespace": _normalize_namespace(data),
            "stdout": stdout_buf.getvalue()}


def _leave_an_unset_search_limit_open(argv: list[str], namespace: dict) -> None:
    """ADR-034: without ``--limit`` the form of the reply decides, not the parser."""
    if "--limit" not in argv:
        assert namespace["limit"] == 50, argv
        namespace["limit"] = None


def test_corpus_parity():
    import los

    parser = los.build_parser()
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    failures: list[str] = []
    for index, entry in enumerate(corpus["cases"]):
        argv = entry["argv"]
        recorded = entry["result"]
        # These two historical rejections are the exact JSON flags B1 adds.
        # Derive every other argument from the frozen old no-flag observation.
        added_json = argv in (["generate", "--json"], ["validate", "--json"])
        if "namespace" in recorded:
            recorded["namespace"].setdefault("as_of", None)
        if added_json:
            assert recorded["error"]["exit"] == 2
            assert "--json" in recorded["error"]["stderr"]
            baseline = next(row["result"] for row in corpus["cases"]
                            if row["argv"] == argv[:1] and "namespace" in row["result"])
            recorded = copy.deepcopy(baseline)
        actual = _without_stage6_choice(_run(parser, argv))
        retired = _retired_command(argv)
        if retired:
            _assert_retired_refusal(actual, retired)
            continue
        recorded = _current_recorded_errors(recorded)
        # Registered-subcommand normalization (none yet; see unit test).
        subcommand = recorded.get("namespace", {}).get("command")
        if subcommand is not None and "namespace" in recorded:
            handler = _handler_for_subcommand(subcommand)
            if handler is not None and handler.startswith(
                    "learning_os.adapters.cli.invoke:"):
                recorded = {"namespace": _normalize_registered_namespace(
                    _normalize_namespace(recorded["namespace"]), handler)}
            else:
                recorded = {"namespace": _normalize_namespace(recorded["namespace"])} \
                    if "namespace" in recorded else recorded
        elif "namespace" in recorded:
            recorded = {"namespace": _normalize_namespace(recorded["namespace"])}
        if "namespace" in recorded:
            recorded["namespace"].setdefault("as_of", None)
        if added_json:
            recorded["namespace"]["json"] = True
        if argv and argv[0] in ("related", "backup-manifest"):
            if "namespace" in recorded:
                if argv[0] == "related":
                    recorded["namespace"].setdefault("offset", 0)
                    recorded["namespace"].setdefault("limit", 20)
                    recorded["namespace"].setdefault("expected_snapshot", None)
                else:
                    recorded["namespace"].setdefault("skip_plugin_state", False)
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if argv and argv[0] == "material-span":
            if "namespace" in recorded:
                recorded["namespace"].update(layout=False, picture=False, compact=False, reply=None)
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if argv and argv[0] in ("inspect", "resume"):
            if "namespace" in recorded:
                recorded["namespace"].setdefault("reply", None)
                if argv[0] == "inspect":
                    recorded["namespace"].setdefault("lecture", None)
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if argv and argv[0] == "dossier":
            if "namespace" in recorded:
                recorded["namespace"].setdefault("projection", "full")
                recorded["namespace"].setdefault("include_evidence", False)
                recorded["namespace"].setdefault("include_source_map", False)
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if argv and argv[0] == "search":
            if "namespace" in recorded:
                recorded["namespace"].setdefault("projection", "full")
                recorded["namespace"].setdefault("reply", None)
                _leave_an_unset_search_limit_open(argv, recorded["namespace"])
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if argv and argv[0] == "note-read":
            if "namespace" in recorded:
                recorded["namespace"].setdefault("reply", None)
                recorded["namespace"].setdefault("toc", False)
                recorded["namespace"].setdefault("section", None)
                recorded["namespace"].setdefault("query", None)
                recorded["namespace"].setdefault("context_sections", 0)
                recorded["namespace"].setdefault("omit_frontmatter", False)
                recorded["namespace"].setdefault("projection", "full")
            elif "error" in recorded:
                recorded = _normalize_error_usage(parser, copy.deepcopy(recorded), argv[0])
        if "namespace" in recorded and "namespace" in actual:
            if recorded["namespace"] != actual["namespace"]:
                failures.append(f"case {index} argv={argv}: namespace differs")
        elif "error" in recorded and "error" in actual:
            if recorded["error"].get("stderr") != actual["error"]["stderr"]:
                failures.append(f"case {index} argv={argv}: full stderr differs")
            if recorded["error"]["exit"] != actual["error"]["exit"] or \
                    recorded["error"]["first_line"] != actual["error"]["first_line"]:
                failures.append(
                    f"case {index} argv={argv}: error differs "
                    f"(want {recorded['error']['exit']} "
                    f"{recorded['error']['first_line']!r}, got "
                    f"{actual['error']['exit']} {actual['error']['first_line']!r})")
        else:
            failures.append(f"case {index} argv={argv}: success/error differs")
        if len(failures) >= 10:
            break
    assert not failures, f"{FIX}\n" + "\n".join(failures)


def test_capability_schema_check_passes():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import generate_capability_schemas
    finally:
        del sys.path[0]
    assert generate_capability_schemas.main(["--check"]) == 0, FIX


def _normalize_error_usage(parser, recorded, command: str):
    """Rewrite only the generated subcommand usage prefix after adding declared flags."""
    prefix, separator, body = recorded["error"]["stderr"].partition(f"los {command}: error:")
    assert separator and prefix.startswith(f"usage: los {command}")
    subparsers_action = next(
        action for action in parser._actions
        if isinstance(action, argparse._SubParsersAction))
    usage = subparsers_action.choices[command].format_usage()
    recorded["error"]["stderr"] = usage + separator + body
    recorded["error"]["first_line"] = usage.strip().splitlines()[0]
    return recorded


def _normalize_claim_surface_observation(parser, argv, recorded):
    """Keep old-source observations; account only for declared option additions.

    Changed command declarations own their usage prefix. Error bodies, exits,
    stdout and all historical argument values remain exact.
    """
    result = copy.deepcopy(recorded)
    command = result.get("namespace", {}).get("command") or (argv[0] if argv else "")
    additions = {"goal": {"authorize": False, "audit_file": None},
                 "route-patch": {"claim_evidence": None},
                 "material-span": {"material": None, "file_sha256": None,
                                   "layout": False, "picture": False, "compact": False, "reply": None},
                 "inspect": {"reply": None, "lecture": None},
                 "resume": {"reply": None},
                 # Plan C: the hook-injected study scope.
                 "material-context": {"session": None},
                 # R07: canonical-only degraded backup flag.
                 "backup-manifest": {"skip_plugin_state": False},
                 # Cognitive I/O Phase 1 & 3: additive projection and section-selective flags.
                 "dossier": {"projection": "full", "include_evidence": False, "include_source_map": False},
                 "search": {"projection": "full", "reply": None},
                 "note-read": {"toc": False, "section": None, "query": None,
                               "context_sections": 0, "omit_frontmatter": False, "projection": "full",
                               "reply": None}}
    if command not in additions:
        return result
    if "namespace" in result:
        for name, default in additions[command].items():
            assert name not in result["namespace"], (command, name)
            result["namespace"][name] = default
        if command == "search":
            _leave_an_unset_search_limit_open(argv, result["namespace"])
    elif command in ("material-span", "material-context", "backup-manifest", "inspect", "resume", "dossier", "search", "note-read"):
        # Added options changed the usage line; the error body stays exact.
        _normalize_error_usage(parser, result, command)
    elif command == "goal":
        frozen_error_cases = {
            ("goal", "X", "--reject", "--reject", "--defer"),
            ("goal", "X", "--reject", "--reviewed-sha256", "ab" * 32),
        }
        assert tuple(argv) in frozen_error_cases
        _normalize_error_usage(parser, result, command)
    return result


@pytest.mark.parametrize("argv,field,value", [
    (["goal", "lineage-stale:covers:route-demo@" + "a"*64, "--authorize"], "authorize", True),
    (["goal", "claims-audit:" + "a"*64, "--close", "--audit-file", "/scratch/audit.yaml", "--check"], "audit_file", "/scratch/audit.yaml"),
    (["route-patch", "unit-demo", "route-demo", "--changes", "{}", "--claim-evidence", "{}", "--check"], "claim_evidence", {}),
    (["material-span", "--material", "example.pdf", "--pages", "pdf p. 11", "--extract", "--layout"], "layout", True),
    (["claim-check", "--note", "note-demo"], "_operation", "claim.check"),
    (["claim-review-record", "--note", "note-demo", "--expected-note-revision", "1",
      "--claim", "claim-example", "--expected-claim-sha256", "sha256:" + "a" * 64,
      "--expected-evidence-digest", "b" * 64, "--verdict", "supports"], "_operation", "claim.review.record"),
])
def test_claim_surface_additions_parse_without_rewriting_historical_corpus(argv, field, value):
    import los
    assert _run(los.build_parser(), argv)["namespace"][field] == value


def test_research_context_surface_parses_all_declared_options():
    import los

    parser = los.build_parser()
    parsed = parser.parse_args([
        "research-context", "expected value", "--source", "source-demo-book",
        "--unit", "unit-demo", "--workspace", "workspace-demo", "--concept",
        "concept-expected-value", "--budget-chars", "1000", "--json",
    ])
    assert parsed._operation == "research.context"
    assert (parsed.query, parsed.source, parsed.unit, parsed.workspace, parsed.concept) == (
        "expected value", "source-demo-book", "unit-demo", "workspace-demo", "concept-expected-value",
    )
    assert parsed.budget_chars == 1000 and parsed.json
    assert parser.parse_args(["research-context", "expected value"]).budget_chars == 6000
    assert _run(parser, ["research-context"])["error"]["exit"] == 2


@pytest.mark.parametrize("argv", [
    ["material-search", "expected value"],
    ["material-span", "unit-demo-l01", "route-demo"],
    ["material-study-span", "unit-demo-l01", "route-demo", "--extract"],
])
def test_r3e_compact_flags_are_opt_in(argv):
    import los

    parser = los.build_parser()
    assert _run(parser, argv)["namespace"]["compact"] is False
    assert _run(parser, [*argv, "--compact"])["namespace"]["compact"] is True


def test_actual_old_source_supplement_parity():
    """Additional old-source observations retain full stdout and stderr."""
    import los

    corpus = json.loads((ROOT / "tests/architecture/cli-parity-supplement.json")
                        .read_text(encoding="utf-8"))
    assert sum(row["count"] for row in corpus["sources"].values()) == 265
    assert len(corpus["cases"]) == 265
    parser = los.build_parser()
    for row in corpus["cases"]:
        actual = _without_stage6_choice(_run(parser, row["argv"]))
        retired = _retired_command(row["argv"])
        if retired:
            _assert_retired_refusal(actual, retired)
            continue
        recorded = copy.deepcopy(row["result"])
        if "namespace" in recorded:
            namespace = _normalize_namespace(recorded["namespace"])
            namespace.setdefault("as_of", None)
            handler = _handler_for_subcommand(namespace.get("command"))
            if handler and handler.startswith("learning_os.adapters.cli.invoke:"):
                namespace = _normalize_registered_namespace(namespace, handler)
            recorded["namespace"] = namespace
        recorded = _normalize_claim_surface_observation(parser, row["argv"], recorded)
        assert actual == _current_recorded_errors(recorded), row["source"]


# --------------------------------------------------- selective import parity


def test_lazy_operation_map_matches_register_decorators():
    import ast

    from learning_os.app.handlers import HANDLER_MODULES, OPERATION_MODULES

    handlers_dir = ROOT / "tools/learning_os/app/handlers"
    scanned: dict[str, str] = {}
    modules: set[str] = set()
    for path in sorted(handlers_dir.glob("*.py")):
        if path.name in {"__init__.py", "_shared.py"}:
            continue
        module = path.stem
        modules.add(module)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for decorator in node.decorator_list:
                if (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Name)
                    and decorator.func.id == "register"
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                    and isinstance(decorator.args[0].value, str)
                ):
                    operation = decorator.args[0].value
                    assert operation not in scanned, operation
                    scanned[operation] = module
    assert OPERATION_MODULES == scanned
    assert set(HANDLER_MODULES) == modules
    assert len(HANDLER_MODULES) == len(set(HANDLER_MODULES))
    assert len(OPERATION_MODULES) == 115


def test_lazy_registration_imports_only_the_requested_handler():
    import os
    import subprocess

    script = (
        "import sys\n"
        "import learning_os.adapters.cli_entry\n"
        "assert 'learning_os.app.outcomes' not in sys.modules\n"
        "import learning_os.app.pipeline\n"
        "assert 'learning_os.app.outcomes' not in sys.modules\n"
        "assert 'learning_os.app.handlers' not in sys.modules\n"
        "from learning_os.app.handlers import ensure_registered\n"
        "from learning_os.app.registry import REGISTRY\n"
        "assert ensure_registered('material.search') is True\n"
        "assert ensure_registered('not.an.operation') is False\n"
        "assert 'material.search' in REGISTRY and 'note.search' not in REGISTRY\n"
        "assert 'learning_os.app.handlers.materials' in sys.modules\n"
        "assert 'learning_os.app.handlers.notes' not in sys.modules\n"
        "assert 'learning_os.app.outcomes' not in sys.modules\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "tools")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run(
        [sys.executable, "-B", "-c", script], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["--root", "{root}", "--help"],
        ["--help", "--root", "{root}"],
        ["--root={root}", "--help"],
        ["--lock-timeout", "2", "--help"],
        ["--lock-timeout", "-1", "--help"],
        ["--lock-timeout=-1", "--help"],
        ["--as-of", "2026-01-01", "--help"],
        ["--as-of", "abc", "--help"],
        ["--root=-x", "--help"],
        ["--root", "{root}", "--root", "{root}", "--help"],
        ["--help", "--bogus"],
    ],
)
def test_help_fast_path_matches_real_parser(tmp_path: Path, argv: list[str]):
    import os
    import subprocess

    args = [part.format(root=tmp_path) for part in argv]
    env = dict(os.environ)
    env.pop("LOS_GATE_SOCK", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools/los.py"), *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    from learning_os.adapters.cli_parser import agent_help

    assert done.returncode == 0, done.stderr
    assert done.stdout == agent_help()
    assert done.stderr == ""


def test_help_fast_path_leaves_parser_errors_unchanged(tmp_path: Path):
    import os
    import subprocess

    env = dict(os.environ)
    env.pop("LOS_GATE_SOCK", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for argv in (
        ["--root", "--help"],
        ["--root", "-x", "--help"],
        ["--root", "--bogus", "--help"],
        ["--lock-timeout", "abc", "--help"],
        ["--lock-timeout=abc", "--help"],
        ["--as-of", "-x", "--help"],
        ["--root", str(tmp_path), "--not-a-command"],
    ):
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools/los.py"), *argv],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 2, (argv, done.stdout, done.stderr)
        assert done.stdout == ""
        assert "usage: los" in done.stderr
