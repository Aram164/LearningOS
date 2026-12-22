"""Python jsonschema vs Ajv standalone differential agreement.

Paired-gate test: needs the sibling UI checkout (which carries the checked-in
Ajv validator), node, and the current producer schema closure. Skips with an explicit reason
when the UI sibling or node is absent, so Core stays usable alone; a missing
checked-in validator is a failure, never a skip. Verdict booleans are
compared, not error sets (Ajv reports short; Python reports all).
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from learning_os.store.contracts.bundle import build_bundle, digest_of
from learning_os.store.contracts.json_schema import core_format_checker, schema_registry
from learning_os.store.contracts.manifest_contract import load_contract

pytestmark = [pytest.mark.full_repo, pytest.mark.paired]

VALIDATOR_REL = "src/contracts/generated/manifest.validator.cjs"
VERDICT_REL = "scripts/ajv-verdict.mjs"
FIXTURE_REL = "fixture-vault/generated/manifest.json"


class _NoTarget(Exception):
    """A mutation strategy found no suitable instance path in this seed."""


def _paired_ui(repo_root: Path) -> Path:
    ui = repo_root.parent / "obsidian-ui"
    if not ui.is_dir():
        pytest.skip("differential contract test needs the sibling obsidian-ui checkout")
    validator = ui / VALIDATOR_REL
    if not validator.is_file():
        pytest.fail(f"checked-in Ajv validator is missing: {validator}")
    if not (ui / VERDICT_REL).is_file():
        pytest.fail(f"Ajv verdict helper is missing: {ui / VERDICT_REL}")
    if shutil.which("node") is None:
        pytest.skip("differential contract test needs node")
    return ui


def _python_validator(repo_root: Path) -> Draft202012Validator:
    schema = json.loads((repo_root / load_contract(repo_root)["schema_path"]).read_text(encoding="utf-8"))
    return Draft202012Validator(
        schema,
        registry=schema_registry(repo_root / "system" / "schema"),
        format_checker=core_format_checker(),
    )


def _ajv_verdicts(ui: Path, tmp_path: Path, samples: dict[str, Any],
                  subschema: dict | None = None) -> dict[str, dict]:
    paths = []
    for name, value in samples.items():
        sample = tmp_path / f"{name}.json"
        sample.write_text(json.dumps(value), encoding="utf-8")
        paths.append(str(sample))
    command = ["node", str(ui / VERDICT_REL)]
    if subschema is not None:
        schema_path = tmp_path / "subschema.json"
        schema_path.write_text(json.dumps(subschema), encoding="utf-8")
        command += ["--subschema", str(schema_path)]
    else:
        command += [str(ui / VALIDATOR_REL)]
    try:
        completed = subprocess.run(
            command + paths, capture_output=True, text=True, timeout=300, check=False)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"ajv-verdict timed out: {exc}")
    if completed.returncode != 0:
        pytest.fail(f"ajv-verdict failed: {completed.stderr.strip()}")
    return {entry["sample"]: entry for entry in json.loads(completed.stdout)}


# -- mutation strategies: each mutates one copy in place ---------------------
# Every strategy guards its path and raises _NoTarget when the seed lacks it.
# A mutation Python still accepts is discarded as non-discriminating.

def _s_drop_required_top(manifest: dict) -> None:
    if "programs" not in manifest:
        raise _NoTarget("no programs key")
    del manifest["programs"]


def _s_unknown_top(manifest: dict) -> None:
    manifest["__unknown_top_probe__"] = 1


def _s_mistype_version(manifest: dict) -> None:
    generated = manifest.get("_generated")
    if not isinstance(generated, dict) or not isinstance(generated.get("contract_version"), int):
        raise _NoTarget("no integer contract_version")
    generated["contract_version"] = "11"


def _s_unknown_generated_key(manifest: dict) -> None:
    generated = manifest.get("_generated")
    if not isinstance(generated, dict):
        raise _NoTarget("no _generated")
    generated["__probe__"] = 1


def _s_wrong_nested_type(manifest: dict) -> None:
    for key in ("programs", "units"):
        items = manifest.get(key)
        if isinstance(items, list) and items and isinstance(items[0].get("id"), str):
            items[0]["id"] = 123
            return
    raise _NoTarget("no string id under programs/units")


def _s_enum(manifest: dict) -> None:
    programs = manifest.get("programs")
    if isinstance(programs, list) and programs and "status" in programs[0]:
        programs[0]["status"] = "__invalid__"
        return
    modules = manifest.get("modules")
    if isinstance(modules, list) and modules and "kind" in modules[0]:
        modules[0]["kind"] = "__invalid__"
        return
    raise _NoTarget("no program status or module kind")


def _s_unique_items(manifest: dict) -> None:
    for key, field in (("modules", "thematic_group_ids"),
                       ("projects", "relationship_ids")):
        items = manifest.get(key)
        if (isinstance(items, list) and items
                and isinstance(items[0].get(field), list) and items[0][field]):
            items[0][field] = [*items[0][field], items[0][field][0]]
            return
    raise _NoTarget("no non-empty unique-items array")


def _s_allof_break(manifest: dict) -> None:
    """Break a nested requirement inside an allOf-governed record."""

    syntheses = manifest.get("unit_material_syntheses")
    if not (isinstance(syntheses, list) and syntheses):
        raise _NoTarget("no unit material synthesis")
    for field in ("freshness", "completeness"):
        if field in syntheses[0]:
            del syntheses[0][field]
            return
    raise _NoTarget("no freshness/completeness branch")


def _s_unevaluated_props(manifest: dict) -> None:
    syntheses = manifest.get("unit_material_syntheses")
    if not (isinstance(syntheses, list) and syntheses):
        raise _NoTarget("no unit material synthesis")
    syntheses[0]["__unevaluated_probe__"] = 1


def _s_ref_target(manifest: dict) -> None:
    """Corrupt a record validated through a cross-document $ref."""

    projects = manifest.get("projects")
    if isinstance(projects, list) and projects and "status" in projects[0]:
        projects[0]["status"] = 123
        return
    modules = manifest.get("modules")
    if isinstance(modules, list) and modules and isinstance(modules[0].get("id"), str):
        modules[0]["id"] = 123
        return
    raise _NoTarget("no project status or module id")


def _s_bad_format(manifest: dict) -> None:
    # One `date` mutation is enough here: test_format_vocabulary_agreement
    # compares both sides on every format the contract declares.
    deadlines = manifest.get("academic_deadlines")
    if isinstance(deadlines, list) and deadlines and "start_date" in deadlines[0]:
        deadlines[0]["start_date"] = "not-a-date"
        return
    raise _NoTarget("no deadline start_date")

MUTATIONS = [
    ("drop-required-top", [_s_drop_required_top]),
    ("unknown-top", [_s_unknown_top]),
    ("mistype-version", [_s_mistype_version]),
    ("unknown-generated-key", [_s_unknown_generated_key]),
    ("wrong-nested-type", [_s_wrong_nested_type]),
    ("enum", [_s_enum]),
    ("unique-items", [_s_unique_items]),
    ("allof-break", [_s_allof_break]),
    ("unevaluated-props", [_s_unevaluated_props]),
    ("ref-target", [_s_ref_target]),
    ("bad-format", [_s_bad_format]),
]


def _seeds(ui: Path, repo_root: Path) -> dict[str, dict]:
    seeds: dict[str, dict] = {}
    fixture = ui / FIXTURE_REL
    if not fixture.is_file():
        pytest.fail(f"UI fixture manifest is missing: {fixture}")
    seeds["fixture"] = json.loads(fixture.read_text(encoding="utf-8"))
    core_manifest = repo_root / "generated" / "manifest.json"
    if core_manifest.is_file():
        seeds["core"] = json.loads(core_manifest.read_text(encoding="utf-8"))
    return seeds


def test_seeds_are_valid_under_python(repo_root: Path) -> None:
    ui = _paired_ui(repo_root)
    validator = _python_validator(repo_root)
    for name, seed in _seeds(ui, repo_root).items():
        errors = list(validator.iter_errors(seed))
        assert not errors, f"seed {name} is not Python-valid: {errors[0].message}"


def test_differential_agreement(repo_root: Path, tmp_path: Path) -> None:
    ui = _paired_ui(repo_root)
    validator = _python_validator(repo_root)
    seeds = _seeds(ui, repo_root)

    samples: dict[str, Any] = {}
    expected: dict[str, bool] = {}
    for seed_name, seed in seeds.items():
        samples[f"seed-{seed_name}"] = seed
        expected[f"seed-{seed_name}.json"] = True
    for class_id, strategies in MUTATIONS:
        survivors = 0
        notes = []
        for index, strategy in enumerate(strategies):
            mutant = copy.deepcopy(seeds["fixture"])
            try:
                strategy(mutant)
            except _NoTarget as exc:
                notes.append(f"{strategy.__name__}: no target ({exc})")
                continue
            python_errors = list(validator.iter_errors(mutant))
            if not python_errors:
                notes.append(f"{strategy.__name__}: non-discriminating")
                continue
            survivors += 1
            name = f"mutant-{class_id}-{index}"
            samples[name] = mutant
            expected[f"{name}.json"] = False
        assert survivors >= 1, f"mutation class {class_id} has no survivor: {notes}"

    verdicts = _ajv_verdicts(ui, tmp_path, samples)
    mismatches = []
    for name, want in sorted(expected.items()):
        got = verdicts[name]["valid"]
        if got != want:
            python_errors = [e.message for e in validator.iter_errors(samples[name.removesuffix(".json")])]
            mismatches.append(
                f"{name}: want valid={want}, Ajv says {got}; "
                f"python: {python_errors[:2]}; ajv: {verdicts[name]['errors'][:2]}")
    assert not mismatches, "Python/Ajv disagreement:\n" + "\n".join(mismatches)


def _format_subschemas(repo_root: Path, tmp_path: Path) -> dict[str, dict]:
    del tmp_path
    bundle = json.loads(build_bundle(repo_root / load_contract(repo_root)["schema_path"], repo_root / "system" / "schema"))
    found: dict[str, dict] = {}

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            if (isinstance(node.get("format"), str) and node["format"] not in found
                    and node.get("type") == "string"):
                found[node["format"]] = node
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(bundle["root"])
    for resource in bundle["resources"]:
        visit(resource["schema"])
    return found


def test_format_vocabulary_agreement(repo_root: Path, tmp_path: Path) -> None:
    """Core's production checker and the UI's Ajv agree on every case.

    Until 2026-11-21 Core used jsonschema's bare FormatChecker(), which
    without the optional rfc3339-validator/rfc3987 packages checks neither
    date-time nor uri, so the producer silently accepted what Ajv refuses.
    Core now ports ajv-formats' full date-time and uri checks
    (``core_format_checker``); these cases hold the two sides together.
    """
    ui = _paired_ui(repo_root)
    subs = _format_subschemas(repo_root, tmp_path)
    cases = {
        "date": ["2026-01-01", "not-a-date", "2026-02-30", "2024-02-29", "20260101"],
        "date-time": [
            "2026-01-01T00:00:00Z", "not-a-datetime", "2026-01-01T00:00:00",
            "2026-01-01", "2026-01-01 00:00:00+01:00", "20260101T000000Z",
            "2026-02-30T00:00:00Z", "2026-12-31T23:59:60Z", "2026-12-31T22:59:60Z",
            "2026-11-21t09:00:00.5z", "2026-11-21T09:00:00+0200",
            "2026-11-21T09:00:00+24:00", "2026-11-21T24:00:00Z",
            "2026-01-01T00:00:00Z\n", "2026-11-21T09:00:00.123456789-05:00",
        ],
        "uri": [
            "https://example.com/x", "::::", "conversation://learningos-app/abc",
            "relative/path", "mailto:a@b.c", "https://exa mple.com", "urn:isbn:123",
            "https://example.com/a?b=c#d", "http://[::1]:8080/", "https://example.com/%zz",
            "x:", "https://example.com/\u00fc", "//example.com/x",
        ],
    }
    assert set(cases) <= set(subs), f"missing format subschemas: {set(cases) - set(subs)}"
    registry = schema_registry(repo_root / "system" / "schema")
    disagreements = []
    for name, values in cases.items():
        python = Draft202012Validator(
            subs[name], registry=registry, format_checker=core_format_checker())
        samples = {f"{name}-{index}": value for index, value in enumerate(values)}
        verdicts = _ajv_verdicts(ui, tmp_path, samples, subschema=subs[name])
        for key, value in samples.items():
            python_valid = not list(python.iter_errors(value))
            ajv_valid = verdicts[f"{key}.json"]["valid"]
            if python_valid != ajv_valid:
                disagreements.append(f"{name} {value!r}: Core={python_valid} Ajv={ajv_valid}")
        # Each format still separates its canonical good and bad values.
        assert not list(python.iter_errors(values[0])), f"{name}: Core rejects {values[0]!r}"
        assert list(python.iter_errors(values[1])), f"{name}: Core accepts {values[1]!r}"
    assert not disagreements, "Core/Ajv format disagreement:\n" + "\n".join(disagreements)


def test_generated_lock_matches_hand_mirrored_lock(repo_root: Path) -> None:
    """Every scalar the generator emits must equal the hand-mirrored lock."""

    ui = _paired_ui(repo_root)
    version = load_contract(repo_root)["contract_version"]
    production = json.loads((ui / "contracts" / f"manifest-v{version}.lock.json").read_text(
        encoding="utf-8"))
    generated = json.loads((ui / "src" / "contracts" / "generated"
                            / "manifest.contract.lock.json").read_text(encoding="utf-8"))
    for key in ("contract_version", "mirrors", "schema_path", "schema_sha256",
                "closure_sha256", "top_level_keys", "generated_keys",
                "index_keys", "forbidden_top_level_keys"):
        assert generated[key] == production[key], f"generated lock drifts on {key}"
    closure = digest_of(build_bundle(repo_root / load_contract(repo_root)["schema_path"], repo_root / "system" / "schema"))
    assert generated["closure_sha256"] == closure, (
        "generated schema closure is stale; regenerate the Core bundle and UI validator")
    header = (ui / VALIDATOR_REL).read_text(encoding="utf-8").splitlines()[:10]
    assert f"// Closure: {closure}" in header, (
        "Ajv validator and current producer schema closure disagree")


def test_full_scale_core_manifest(repo_root: Path, tmp_path: Path) -> None:
    import time

    ui = _paired_ui(repo_root)
    core_manifest = repo_root / "generated" / "manifest.json"
    if not core_manifest.is_file():
        pytest.skip("full-scale check needs repository/generated/manifest.json")
    manifest = json.loads(core_manifest.read_text(encoding="utf-8"))
    started = time.perf_counter()
    python_errors = list(_python_validator(repo_root).iter_errors(manifest))
    python_seconds = time.perf_counter() - started
    assert not python_errors, f"core manifest is not Python-valid: {python_errors[0].message}"
    started = time.perf_counter()
    verdicts = _ajv_verdicts(ui, tmp_path, {"core-manifest": manifest})
    ajv_seconds = time.perf_counter() - started
    assert verdicts["core-manifest.json"]["valid"] is True
    # The generated Ajv prototype is not the decoder the app actually runs.
    # Loading the full producer output through ManifestStore caught a real
    # withdrawal-deadline rejection that both schema engines accepted.
    helper = ui / "tests" / "production-manifest-verdict.js"
    assert helper.is_file(), f"production ManifestStore helper is missing: {helper}"
    completed = subprocess.run(
        ["node", str(helper), str(core_manifest)], capture_output=True,
        text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, (
        f"production ManifestStore rejected Core's manifest: "
        f"{completed.stdout.strip()} {completed.stderr.strip()}")
    production = json.loads(completed.stdout)
    assert production == {
        "valid": True,
        "ready": True,
        "snapshot_id": manifest["_generated"]["snapshot_id"],
        "source_revision": manifest["_generated"]["source_revision"],
        "module_count": len(manifest["modules"]),
    }
    print(f"\nfull-scale 16MB manifest: python {python_seconds:.1f}s, "
          f"ajv subprocess {ajv_seconds:.1f}s (informational only)")


def test_core_ui_relation_semantics_set_parity(repo_root: Path) -> None:
    """Core vocabulary and UI graph.ts agree as sets while preserving distinct orders."""
    from learning_os.domain.relations import is_active
    from learning_os.domain.vocabulary import (
        PREREQUISITE_RELATIONS,
        RELATION_TYPES,
        SYMMETRIC_RELATIONS,
    )

    ui = _paired_ui(repo_root)
    graph_source = (ui / "src/features/atlas/graph.ts").read_text(encoding="utf-8")
    for forbidden in ("child_process", "tools/los.py", "spawnSync", "execFileSync"):
        assert forbidden not in graph_source, f"UI graph.ts must stay pure (found {forbidden})"

    script = r"""
const path = require('path');
const { createSourceModuleLoader } = require('./tests/source-module-loader');
const load = createSourceModuleLoader(process.cwd());
const g = load('src/features/atlas/graph.ts');
const records = [
  { id: 'concept-a', type: 'concept', title: 'Alpha' },
  { id: 'concept-b', type: 'concept', title: 'Beta' },
  { id: 'concept-c', type: 'concept', title: 'Gamma' },
];
const relations = [
  { from: 'concept-a', type: 'requires', to: 'concept-b', context: null, source: null, status: 'active' },
  { from: 'concept-c', type: 'builds-on', to: 'concept-b', context: null, source: null },
  { from: 'concept-a', type: 'contrasts-with', to: 'concept-c', context: null, source: null, status: 'active' },
  { from: 'concept-b', type: 'equivalent-to', to: 'concept-c', context: null, source: null, status: 'active' },
  { from: 'concept-a', type: 'derives', to: 'concept-c', context: null, source: null, status: 'active' },
  { from: 'concept-a', type: 'requires', to: 'concept-c', context: null, source: null, status: 'retracted' },
  { from: 'concept-b', type: 'builds-on', to: 'concept-a', context: null, source: null, status: 'vetoed' },
];
const byId = new Map(records.map((r) => [r.id, r]));
const store = {
  get: (id) => byId.get(id) ?? null,
  of: (type) => records.filter((r) => r.type === type),
  modules: () => [],
  moduleConceptEdges: () => [],
  relations: () => relations,
};
const graph = g.buildAtlasGraph(store);
const layers = Object.fromEntries(
  ['requires', 'builds-on', 'derives', 'generalizes', 'contrasts-with', 'equivalent-to', 'applies-in', 'motivates', 'unknown']
    .map((t) => [t, g.relationLayer(t)])
);
const traversalIds = new Set([
  ...[...graph.prerequisiteEdges.values()].flat().map((e) => e.id),
  ...[...graph.semanticEdges.values()].flat().map((e) => e.id),
  ...[...graph.unrecognizedEdges.values()].flat().map((e) => e.id),
]);
const historyMapIds = [...new Map(
  [...graph.historyEdges.values()].flat().map((e) => [e.id, e.status])
).entries()].sort();
console.log(JSON.stringify({
  strict: g.STRICT_RELATION_TYPES,
  semantic: g.SEMANTIC_RELATION_TYPES,
  layers,
  activeIds: [...traversalIds].sort(),
  historyIds: historyMapIds,
  edges: Object.fromEntries(graph.edges.map((e) => [e.id, {
    layer: e.layer, studyFrom: e.studyFrom, studyTo: e.studyTo,
    prerequisiteId: e.prerequisiteId, dependentId: e.dependentId, status: e.status,
  }])),
}));
"""
    completed = subprocess.run(
        ["node", "-e", script],
        cwd=ui, capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr.strip() or completed.stdout.strip()
    ui_data = json.loads(completed.stdout)

    # Distinct declaration orders preserved; sets strictly equal.
    assert PREREQUISITE_RELATIONS == ("requires", "builds-on")
    assert tuple(ui_data["strict"]) == ("builds-on", "requires")
    assert set(ui_data["strict"]) == set(PREREQUISITE_RELATIONS)

    assert set(ui_data["strict"]).isdisjoint(set(ui_data["semantic"]))
    assert set(ui_data["strict"]) | set(ui_data["semantic"]) == set(RELATION_TYPES)
    assert set(SYMMETRIC_RELATIONS) <= set(ui_data["semantic"])

    for rtype in PREREQUISITE_RELATIONS:
        assert ui_data["layers"][rtype] == "strict"
    for rtype in set(RELATION_TYPES) - set(PREREQUISITE_RELATIONS):
        assert ui_data["layers"][rtype] == "semantic"
    assert ui_data["layers"]["unknown"] == "unrecognized"

    # Active/historical lifecycle & directional/symmetric semantics parity.
    assert is_active({"from": "a", "type": "requires", "to": "b"}) is True
    assert is_active({"from": "a", "type": "requires", "to": "b", "status": "active"}) is True
    assert is_active({"from": "a", "type": "requires", "to": "b", "status": "retracted"}) is False
    assert is_active({"from": "a", "type": "requires", "to": "b", "status": "vetoed"}) is False
    assert ui_data["activeIds"] == [
        "concept-a--contrasts-with--concept-c",
        "concept-a--derives--concept-c",
        "concept-a--requires--concept-b",
        "concept-b--equivalent-to--concept-c",
        "concept-c--builds-on--concept-b",
    ]
    assert ui_data["historyIds"] == [
        ["concept-a--requires--concept-c", "retracted"],
        ["concept-b--builds-on--concept-a", "vetoed"],
    ]
    edges = ui_data["edges"]
    assert edges["concept-a--requires--concept-b"] == {
        "layer": "strict", "studyFrom": "concept-b", "studyTo": "concept-a",
        "prerequisiteId": "concept-b", "dependentId": "concept-a", "status": "active",
    }
    assert edges["concept-c--builds-on--concept-b"] == {
        "layer": "strict", "studyFrom": "concept-b", "studyTo": "concept-c",
        "prerequisiteId": "concept-b", "dependentId": "concept-c", "status": "active",
    }
    for sym_id, frm, to in (
        ("concept-a--contrasts-with--concept-c", "concept-a", "concept-c"),
        ("concept-b--equivalent-to--concept-c", "concept-b", "concept-c"),
        ("concept-a--derives--concept-c", "concept-a", "concept-c"),
    ):
        assert edges[sym_id] == {
            "layer": "semantic", "studyFrom": frm, "studyTo": to,
            "prerequisiteId": None, "dependentId": None, "status": "active",
        }

