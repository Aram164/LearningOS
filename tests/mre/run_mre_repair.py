"""Explicit stages only. No automatic provider calls, retries, or deployment."""

from __future__ import annotations

import argparse
import fcntl
import json
import multiprocessing
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import mre_measure as m
import mre_protocol as p
import verify_mre_repair as v

require = p.require


def focused():
    pins = p.source_pins()
    result = {"ok": False, "pins": pins, "checks": []}
    p.save(v.FOCUSED_TESTS_CHECKPOINT, result)
    with tempfile.TemporaryDirectory(prefix="mre-gate-", dir="/private/tmp") as tmp:
        env = dict(os.environ, TMPDIR=tmp, PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTEST_ADDOPTS", None)
        for test in (
            "test_research_tool_server",
            "test_research_executor",
            "test_research_confinement",
        ):
            args = [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "-q",
                "--tb=short",
                f"tests/{test}.py",
            ]
            proc = subprocess.run(
                args, cwd=v.W, env=env, capture_output=True, text=True, timeout=180, check=False
            )
            summary = (proc.stdout + proc.stderr)[-3000:]
            result["checks"].append(
                {"file": test, "returncode": proc.returncode, "summary": summary}
            )
            p.save(v.FOCUSED_TESTS_CHECKPOINT, result)
            require(
                proc.returncode == 0 and "passed" in summary and "skipped" not in summary,
                f"{test} incomplete. See {v.FOCUSED_TESTS_CHECKPOINT}",
            )
    require(p.source_pins() == pins, "source drift")
    result["ok"] = True
    p.save(v.FOCUSED_TESTS_CHECKPOINT, result)
    return {"ok": True, "checks": len(result["checks"])}


def live_turn(base, out, spec, ws, ledger, cap):
    mre, stage = p.helpers()
    managed = p.managed(spec)
    home = base / "codex-home"
    schema = out / "output.schema.json"
    p.save(schema, stage.SCHEMA)
    prompt = p.prompt(spec)
    (out / "prompt.txt").write_text(prompt)
    try:
        mre.write_codex_home(
            home,
            ws,
            model=v.MODEL,
            effort=v.EFFORT,
            with_mre=managed,
            server_extra_args=p.flags(cap) if managed else (),
            trace_dir=out,
            tool_timeout_sec=v.MCP_TIMEOUT_S,
        )
        require(
            (home / "auth.json").stat().st_mode & 0o777 == 0o600,
            "unsafe disposable auth permissions",
        )
        shutil.copyfile(home / "config.toml", out / "codex-config.toml")
        tmp = base / "tmp" if managed else ws.scratch / "native-tmp"
        env = {
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(base / "home"),
            "TMPDIR": str(tmp),
            "LANG": "en_US.UTF-8",
            "CODEX_HOME": str(home),
            "LOS_TRACE_STORE_DENY": str(ws.data_root),
        }
        for key in ("HOME", "TMPDIR"):
            Path(env[key]).mkdir(mode=0o700)
        argv = stage.codex_command(ws, ledger, tmp, managed, schema)
        p.verify_launch(out, argv, managed, cap)
        with m.measured(argv, env, ws, ledger, out, cap if managed else 52, False) as proc:
            proc.communicate(prompt.encode(), timeout=v.RUNNER_TIMEOUT_S)
    finally:
        try:
            sessions = home / "sessions"
            for path in sessions.rglob("rollout-*.jsonl"):
                require(
                    path.is_file()
                    and not path.is_symlink()
                    and path.resolve().is_relative_to(sessions.resolve()),
                    "invalid session file",
                )
                data = path.read_bytes()
                require(
                    not any(
                        key in data
                        for key in (b'"access_token":', b'"refresh_token":', b'"id_token":')
                    ),
                    "unsafe session data",
                )
                v.atomic_write_bytes(
                    out / "codex-sessions" / path.relative_to(sessions), data, mode=0o600
                )
        finally:
            if home.exists():
                shutil.rmtree(home)


def evidence_digest(out):
    return v.seal_payload(
        {
            str(f.relative_to(out)): v.sha256_file(f)
            for f in out.rglob("*")
            if f.is_file() and f != out / "status.json"
        }
    )


def execute(out, spec, cap, live=None):
    """Start each trial with an independent Python import cache."""
    child = multiprocessing.get_context("spawn").Process(
        target=_execute, args=(out, spec, cap, live)
    )
    child.start()
    try:
        child.join(330)
        require(child.exitcode == 0, f"{out.name} did not complete successfully")
    finally:
        if child.is_alive():
            child.terminate()
            child.join(25)
        if child.is_alive():
            child.kill()
            child.join(5)


def _execute(out, spec, cap, live):
    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    os.umask(0o077)
    mre, _ = p.helpers()
    from run_stage_b import _production_snapshot

    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    request = {
        "spec": spec,
        "cap": cap,
        "seal": live["live_seal"] if live else v.load_protocol()["offline_seal"],
    }
    p.save(out / "request.json", request)
    p.save(out / "status.json", {"state": "started"})
    try:
        before = _production_snapshot()
        p.save(out / "before.json", before)
        try:
            run_fixture(out, spec, cap, live, mre)
        finally:
            after = _production_snapshot()
            p.save(out / "after.json", after)
            require(
                before == after and not list(v.RAW.rglob("auth.json")), "cleanup or source drift"
            )
        p.save(out / "status.json", {"state": "finished", "digest": evidence_digest(out)})
    except BaseException as exc:
        p.save(out / "status.json", {"state": "interrupted", "error": str(exc)[:500]})
        raise


def run_fixture(out, spec, cap, live, mre):
    seed = live["live"]["seed"] if live and spec["workload"] == "B" else None
    with tempfile.TemporaryDirectory(prefix="mre-repair-", dir="/private/tmp") as tmp:
        base = Path(tmp)
        ws, fixture, ledger, ops = p.fixture(base, seed, spec.get("name") == "ordinary")
        p.save(out / "fixture-manifest.json", fixture)
        shutil.copyfile(ws.data_root / "tools/los.py", out / "instrumented-los.py")
        initial = v.tree_digest(ws.data_root)
        try:
            if live:
                live_turn(base, out, spec, ws, ledger, cap)
            else:
                argv, env = mre.confined_server_command(ws, *p.flags(cap), trace_dir=out)
                p.check_argv(argv, cap)
                with m.measured(argv, env, ws, ledger, out, cap, True) as proc:
                    m.direct_batch(proc, ops, out)
        finally:
            shutil.copyfile(ledger, out / "children.jsonl")
            require(not (base / "codex-home").exists(), "disposable credentials remain")
            require(v.tree_digest(ws.data_root) == initial, "fixture mutation")
            require(
                v.tree_digest(ws.materials_root)[1] == len(fixture["materials"])
                and all(
                    v.sha256_file(ws.materials_root / f) == h
                    for f, h in fixture["materials"].items()
                ),
                "material mutation",
            )
    require(not base.exists(), "fixture cleanup failed")


def intact(out, request):
    status = p.load(out / "status.json")
    require(
        status["state"] == "finished" and status["digest"] == evidence_digest(out),
        f"interrupted or changed attempt {out.name}, automatic resubmission prohibited",
    )
    require(
        p.load(out / "request.json") == request
        and p.load(out / "before.json") == p.load(out / "after.json"),
        "request or protection mismatch",
    )


def profiles(run=False):
    pins = p.verify_offline()
    protocol = v.load_protocol()
    if not p.PINS.exists():
        require(
            run and protocol["live"] is None and not v.PROFILES.exists(), "missing profile inputs"
        )
        p.save(p.PINS, pins)
    require(p.load(p.PINS) == pins, "profile inputs changed")
    metrics = []
    schedules = [("initial", p.CAPS)]
    for phase, caps in schedules:
        for name in p.PROFILES:
            for cap in caps:
                spec = {"name": name, "cap": cap, "phase": phase}
                out = v.PROFILES / f"{phase}-{name}-{cap}"
                if not out.exists():
                    require(run and protocol["live"] is None, "missing profile")
                    require(p.verify_profile_inputs() == pins, "profile inputs changed")
                    m.pressure()
                    m.census()
                    execute(out, spec, cap)
                intact(out, {"spec": spec, "cap": cap, "seal": protocol["offline_seal"]})
                row = m.profile_score(out, spec)
                row["digest"] = p.load(out / "status.json")["digest"]
                metrics.append(row)
                print(out.name, round(row["wall_s"], 3), flush=True)
        if phase == "initial":
            schedules.append(("repeat", p.extra_caps(metrics)))
    require(len(list(v.PROFILES.iterdir())) == len(metrics), "unplanned profiles")
    report = p.select_cap(metrics)
    if run and not v.PROFILE_CHECKPOINT.exists():
        p.save(v.PROFILE_CHECKPOINT, report)
    require(
        v.canonical_json(p.load(v.PROFILE_CHECKPOINT)) == v.canonical_json(report),
        "profile report drift",
    )
    return report


def freeze():
    protocol = v.load_protocol()
    require(protocol["live"] is None and not v.ATTEMPTS.exists(), "already frozen or started")
    profile = profiles()
    seed = secrets.randbits(128)
    p.ANSWER.parent.mkdir(mode=0o700, exist_ok=True)
    require(not p.ANSWER.exists(), "private fixture already exists, review prior freeze")
    p.save(p.ANSWER, p.recipe(seed), mode=0o600)
    protocol["live"] = p.live_section(seed, profile, p.verify_profile_inputs())
    protocol["live_seal"] = v.live_seal(protocol)
    p.save(v.PROTOCOL_PATH, protocol, mode=0o600)
    return {"live_seal": p.verify_live()["live_seal"], "cap": profile["selected_cap"]}


def launch():
    from mre_assessment import assess, final

    profiles()
    protocol = p.verify_live()
    cap = protocol["live"]["selected_cap"]
    attempts = []
    planned = p.order()
    existing = {x.name for x in v.ATTEMPTS.iterdir()} if v.ATTEMPTS.exists() else set()
    require(
        existing == {x["tag"] for x in planned[: len(existing)]} and len(existing) <= 4,
        "non-prefix trial history",
    )
    for spec in planned:
        if spec["attempt"] == 3 and not attempts[0]["complete"]:
            break
        out = v.ATTEMPTS / spec["tag"]
        try:
            if not out.exists():
                require(p.verify_live() == protocol, "live protocol drift")
                m.pressure()
                m.census()
                execute(out, spec, cap, protocol)
            record = assess(out, spec, protocol)
            attempts.append(record)
        finally:
            final()
        print(spec["tag"], record["collected"], flush=True)
    return final()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--focused",
        action="store_true",
        help="Run the full focused checks, including macOS confinement",
    )
    mode.add_argument("--profile-caps", nargs=3, type=int, metavar=("BASE", "MID", "HIGH"))
    mode.add_argument("--freeze", action="store_true")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.resume != args.live:
        parser.error("live sessions require --live --resume together")
    if args.profile_caps and tuple(args.profile_caps) != p.CAPS:
        parser.error("frozen profile caps are 8 16 24")
    os.umask(0o077)

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    with (v.MRE_RAW / ".runner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.focused:
            require(not p.PINS.exists(), "profile inputs already frozen")
            result = focused()
        elif args.profile_caps:
            result = {"selected_cap": profiles(True)["selected_cap"]}
        elif args.freeze:
            result = freeze()
        else:
            result = launch()
    checkpoint = (
        v.FOCUSED_TESTS_CHECKPOINT
        if args.focused
        else v.PROFILE_CHECKPOINT
        if args.profile_caps
        else v.PROTOCOL_PATH
        if args.freeze
        else v.FINAL_CHECKPOINT
    )
    print(json.dumps({**result, "checkpoint": str(checkpoint)}, sort_keys=True))
    if result.get("ok") is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
