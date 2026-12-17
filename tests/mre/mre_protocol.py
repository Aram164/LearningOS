"""Frozen fixture construction, source binding and cap selection for the local repair trials."""

from __future__ import annotations

import random
import sys
import tempfile
from pathlib import Path
from statistics import median

import replay_mre_repair as replay
import verify_mre_repair as v
from pypdf import PdfReader

require = replay.require
load = v.read_json
save = v.atomic_write_json
CAPS = v.PROFILING_CAPS
PROFILES = ("ordinary", "delayed")
ANSWER = v.MRE_RAW / "private/b-answer-map.json"
PINS = v.CHECKS / "profile-input.json"
HERE = Path(__file__).resolve().parent


def helpers():
    # Verify the original local harness before importing it.
    v.verify_historical_file_hashes()
    import mre_lib
    import run_stage_e

    require(mre_lib.WORKTREE == v.W and mre_lib.OUTPUTS == v.ROOT, "fixture roots changed")
    return mre_lib, run_stage_e


def order():
    return v.load_protocol()["offline"]["live"]["order"]


def source_pins():
    pins = replay.pins()
    require(v.git_status_porcelain(v.W) == "", "commit all experimental changes before trials")
    require(HERE == v.W / "tests/mre", "run the checked-out experiment code")
    require(Path(sys.executable).absolute() == v.W / ".venv/bin/python", "use W/.venv/bin/python")
    require(not list(v.RAW.rglob("auth.json")), "credential discovered under raw")
    v.verify_static_environment(True)
    return dict(
        pins,
        modules={p.name: v.sha256_file(p) for p in sorted(HERE.glob("*.py"))},
        python=sys.version,
        codex_sha256=v.sha256_file(v.CODEX_BIN),
    )


def verify_offline():
    pins = source_pins()
    replay_saved = load(v.REPLAY_CHECKPOINT)
    require(replay.matches_checkpoint(replay_saved, replay.run()), "rerun Stage 3 replay")
    tests = load(v.SELF_TEST_CHECKPOINT)
    require(
        tests["ok"]
        and tests["source_digest"] == pins["source_digest"]
        and tests["replay_sha256"] == v.sha256_file(v.REPLAY_CHECKPOINT)
        and tests["passed"] == len(tests["tests"]) >= 28,
        "rerun verifier self-tests",
    )
    focused = load(v.FOCUSED_TESTS_CHECKPOINT)
    require(focused["ok"] and focused["pins"] == pins, "rerun full focused checks")
    return dict(
        pins,
        gates={
            p.name: v.sha256_file(p)
            for p in (v.FOCUSED_TESTS_CHECKPOINT, v.REPLAY_CHECKPOINT, v.SELF_TEST_CHECKPOINT)
        },
    )


def verify_profile_inputs():
    pins = verify_offline()
    require(load(PINS) == pins, "profile source or gate drift")
    return pins


def build_recipe(seed=None):
    """Derive A or B from a local private seed, including all 52 physical pages."""
    mre, stage = helpers()
    original = [f"TOKEN-{letter}-PAGE-{n:02d}" for letter in "ABCD" for n in range(1, 14)]
    markers = original.copy()
    decoys = {}
    if seed is not None:
        rng = random.Random(seed)
        while any(a == b for a, b in zip(original, markers, strict=True)):
            rng.shuffle(markers)
        first, second = rng.sample(range(51), 2)
        decoys = {first: "The log recorded exit code 0. ", second: "The note cited exit=2. "}
    pages = {paper: [] for paper in mre.PAPERS}
    operations = v.expected_operations()
    for i, marker in enumerate(markers):
        paper = mre.PAPERS[i // 13]
        text = f"Synthetic source {paper}. Page {i % 13 + 1}. {marker}. "
        text = (text + decoys.get(i, "") + stage.WORDS * 8)[:3500]
        require(len(text.encode()) == 3500, "page size drift")
        pages[paper].append(text)
        if i < 51:
            operations[i]["expected_token"] = marker
    return pages, operations


def materialize(root, pages):
    import mre_lib as mre

    files = {}
    for paper, texts in pages.items():
        name = f"papers/{paper}.pdf"
        path = root / name
        mre._write_minimal_pdf(path, texts)
        pdf = PdfReader(path)
        require(len(pdf.pages) == 13, "PDF page count")
        for page, text in zip(pdf.pages, texts, strict=True):
            require(page.extract_text().rstrip("\n") == text, "PDF text mismatch")
        files[name] = v.sha256_file(path)
    return files


def recipe(seed=None):
    pages, ops = build_recipe(seed)
    with tempfile.TemporaryDirectory(prefix="mre-recipe-", dir="/private/tmp") as tmp:
        materials = materialize(Path(tmp), pages)
    if seed is None:
        require(materials == v.BASELINE_MATERIALS, "A fixture drift")
    return {"materials": materials, "operations": ops}


def fixture(base, seed, ordinary=False):
    mre, stage = helpers()
    pages, ops = build_recipe(seed)
    if ordinary:
        for op in ops:
            op["delay_s"] = 0
    workspace, manifest, ledger = stage.make_fixture(base, ops)
    manifest["materials"] = materialize(workspace.materials_root, pages)
    save(workspace.fixture_manifest, manifest)
    require(
        manifest["materials"]
        == (v.BASELINE_MATERIALS if seed is None else load(ANSWER)["materials"]),
        "fixture differs from frozen bytes",
    )
    return workspace, manifest, ledger, ops


def managed(spec):
    return spec["route"] == "mre-evidence-v1"


def prompt(spec):
    _, stage = helpers()
    dispatch = v.canonical_json(stage.command_rows(v.expected_operations()))
    route = stage.MANAGED if managed(spec) else stage.NATIVE + stage.POLLING
    return stage.BODY + route + stage.VERBATIM_ROWS + f"const rows = {dispatch};\n"


def flags(cap):
    require(cap in CAPS, "unknown cap")
    return ("--max-concurrent", str(cap), "--max-pending", "64", "--response-format", "evidence-v1")


def check_argv(argv, cap):
    require(
        "/usr/bin/sandbox-exec" in argv
        and any(s.endswith("/research_tool_server.py") for s in argv),
        "missing confined server",
    )
    for option, value in zip(flags(cap)[::2], flags(cap)[1::2], strict=True):
        require(
            argv.count(option) == 1 and argv[argv.index(option) + 1] == value,
            "wrong option " + option,
        )


def verify_launch(out, argv, managed, cap):
    fixture = load(out / "fixture-manifest.json")
    config = v.verify_config(out, fixture, managed, legacy=False)
    require(config["default_permissions"] == "phase-a", "permission profile changed")
    if managed:
        servers = config["mcp_servers"]
        require(set(servers) == {"learningos_research"}, "unexpected MCP servers")
        check_argv(servers["learningos_research"]["args"], cap)
    mre, stage = helpers()
    require(load(out / "output.schema.json") == stage.SCHEMA, "output schema drift")
    require(
        argv[:2] == [str(v.CODEX_BIN), "exec"]
        and argv[argv.index("-m") + 1] == v.MODEL
        and f'model_reasoning_effort="{v.EFFORT}"' in argv
        and "--json" in argv,
        "wrong model or CLI mode",
    )
    for option, expected in (("--enable", v.FEATURES), ("--disable", mre.DISABLED_FEATURES)):
        require(
            tuple(argv[i + 1] for i, flag in enumerate(argv) if flag == option) == expected,
            "feature drift",
        )
    require(
        "permissions.phase-a.network.enabled=false" in argv
        and 'approval_policy="never"' in argv
        and 'web_search="disabled"' in argv,
        "sandbox drift",
    )


def rankings(metrics):
    times = {
        name: {
            cap: median(m["wall_s"] for m in metrics if m["name"] == name and m["cap"] == cap)
            for cap in CAPS
        }
        for name in PROFILES
    }
    return times, {name: sorted(CAPS, key=row.get) for name, row in times.items()}


def extra_caps(metrics):
    times, ranks = rankings(metrics)
    first, second = ranks["ordinary"][:2]
    if (
        ranks["delayed"].index(first) > ranks["delayed"].index(second)
        or times["ordinary"][second] < times["ordinary"][first] * 1.1
    ):
        return tuple(sorted([first, second], reverse=True))
    return ()


def select_cap(metrics):
    require(all(m["ok"] and m["wall_s"] > 0 for m in metrics), "unsafe profiles")
    first = [(n, c) for n in PROFILES for c in CAPS]
    actual = [(m["name"], m["cap"]) for m in metrics]
    require(actual[:6] == first, "profile order or coverage differs")
    extra = extra_caps(metrics[:6])
    require(
        actual[6:] == [(n, c) for n in PROFILES for c in extra], "unexpected or incomplete repeats"
    )
    times, ranks = rankings(metrics)
    shortlist = [c for c in CAPS if times["ordinary"][c] <= 1.1 * min(times["ordinary"].values())]
    fastest = min(times["delayed"][c] for c in shortlist)
    cap = min(c for c in shortlist if times["delayed"][c] <= 1.2 * fastest)
    return {
        "selected_cap": cap,
        "median_s": {name: {str(cap): t for cap, t in row.items()} for name, row in times.items()},
        "ranks": ranks,
        "shortlist": shortlist,
        "runs": metrics,
    }


def live_section(seed, profile, pins):
    a = recipe()
    b = recipe(seed)
    require(b == load(ANSWER), "private B answer map changed")
    return {
        "selected_cap": profile["selected_cap"],
        "pins": pins,
        "seed": seed,
        "profile_sha256": v.sha256_file(v.PROFILE_CHECKPOINT),
        "fixtures": {"A": v.seal_payload(a), "B": v.seal_payload(b)},
        "prompt_sha256": {s["tag"]: v.sha256_bytes(prompt(s).encode()) for s in order()},
        "answer_sha256": v.sha256_file(ANSWER),
    }


def verify_live():
    protocol = v.load_protocol()
    live = protocol["live"]
    require(live is not None, "freeze the live protocol first")
    require(
        live_section(live["seed"], load(v.PROFILE_CHECKPOINT), verify_profile_inputs()) == live,
        "live pins changed",
    )
    return protocol
