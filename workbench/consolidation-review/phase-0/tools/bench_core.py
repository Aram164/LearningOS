#!/usr/bin/env python3
"""Phase 0, step 0F: time the two Core operations the campaign will touch.

    bench_core.py --root TREE --samples N --out FILE      run N samples, one process each
    bench_core.py --root TREE --sample                     take one sample

A sample loads the repository, builds every output twice in memory and builds
the Atlas boards twice. Nothing is written inside the tree. Each sample records
the revision of its tree, which code it imported, its working directory, the
digest of what it built and its peak memory. --expected-revision is the
revision the tree must have; a sample whose tree is at another revision, or
that imported the code of another tree, is refused.
"""
import argparse
import hashlib
import json
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
from pathlib import Path

GENERATED_AT = "2026-12-21T12:00:00+01:00"


def digest(outputs: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(sorted(outputs)).encode()).hexdigest()


def sample(root: Path) -> dict:
    import learning_os
    from learning_os.derive.projection.atlas_boards import build_atlas_boards
    from learning_os.derive.projection.outputs import generate_all
    from learning_os.store.loading import load_repo

    seconds = {}
    start = time.perf_counter()
    repo = load_repo(root)
    seconds["load_repo"] = time.perf_counter() - start
    start = time.perf_counter()
    first = generate_all(repo, GENERATED_AT)
    seconds["generate_all_cold"] = time.perf_counter() - start
    start = time.perf_counter()
    second = generate_all(repo, GENERATED_AT)
    seconds["generate_all_warm"] = time.perf_counter() - start
    indexes = json.loads(second["manifest.json"])["indexes"]
    start = time.perf_counter()
    cold_boards = build_atlas_boards(repo, indexes)[1]
    seconds["build_atlas_boards_cold"] = time.perf_counter() - start
    start = time.perf_counter()
    warm_boards = build_atlas_boards(repo, indexes)[1]
    seconds["build_atlas_boards_warm"] = time.perf_counter() - start
    head = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    return {"seconds": seconds, "learning_os": str(Path(learning_os.__file__).resolve().parent), "cwd": os.getcwd(),
            "head": head,
            "generated_files": len(second), "board_files": len(warm_boards),
            "outputs_digest": digest(second), "same_outputs_twice": first == second,
            "boards_digest": digest(warm_boards), "same_boards_twice": cold_boards == warm_boards,
            "max_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--environment", default="{}")
    parser.add_argument("--sample", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expected-revision", help="the revision the tree must be at")
    args = parser.parse_args()
    if args.sample:
        print(json.dumps(sample(args.root)))
        return 0
    env = dict(os.environ, PYTHONPATH=str(args.root / "tools") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    command = [sys.executable, __file__, "--root", str(args.root), "--sample"]
    rows = [json.loads(subprocess.run(command, env=env, capture_output=True, text=True, check=True).stdout)
            for _ in range(args.samples)]
    code = str((args.root / "tools" / "learning_os").resolve())
    if any(row["learning_os"] != code for row in rows):
        sys.exit(f"a sample imported its code from another tree: {sorted({row['learning_os'] for row in rows})}")
    heads = sorted({row["head"] for row in rows})
    if len(heads) != 1 or (args.expected_revision and heads != [args.expected_revision]):
        sys.exit(f"the tree is not at the expected revision: found {heads}, expected {args.expected_revision}")
    names = list(rows[0]["seconds"])
    report = {
        "environment": {**json.loads(args.environment), "python": platform.python_version(), "platform": platform.platform(),
                        "machine": platform.machine(), "clock": "time.perf_counter"},
        "tree": str(args.root), "process_isolation": "one fresh process per sample; samples run one after another",
        "measured_at_revision": heads[0], "expected_revision": args.expected_revision,
        "working_directories": sorted({r["cwd"] for r in rows}),
        "sample_count": len(rows), "cold_means": "the first call inside a fresh process", "warm_means": "the second call in the same process",
        "workload": {"generated_files": rows[0]["generated_files"], "board_files": rows[0]["board_files"],
                     "outputs_digest": rows[0]["outputs_digest"], "boards_digest": rows[0]["boards_digest"]},
        "stable": {"same_outputs_twice_in_every_sample": all(r["same_outputs_twice"] for r in rows),
                   "same_boards_twice_in_every_sample": all(r["same_boards_twice"] for r in rows),
                   "same_digest_in_every_sample": len({r["outputs_digest"] for r in rows}) == 1},
        "median_seconds": {name: statistics.median(r["seconds"][name] for r in rows) for name in names},
        "max_rss_bytes_median": statistics.median(r["max_rss_bytes"] for r in rows),
        "raw_max_rss_bytes": [r["max_rss_bytes"] for r in rows],
        "code_imported_from": sorted({r["learning_os"] for r in rows}),
        "raw_samples_seconds": {name: [r["seconds"][name] for r in rows] for name in names},
    }
    text = json.dumps(report, indent=1) + "\n"
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("median_seconds", "stable", "code_imported_from")}))
    return 0 if all(report["stable"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
