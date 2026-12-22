#!/bin/bash
# Phase 0, step 0F: benchmarks for the five operations, run one after another
# with nothing else from this session running. Runs inside the sandbox.
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
NODE=/opt/homebrew/bin/node
OUT="$OWN/out/benchmarks"
mkdir -p "$OUT" "$OWN/out/tools" "$OWN/tmp"
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache"
ENV="{\"python_executable\": \"$PY\", \"node\": \"$($NODE --version)\", \"node_path\": \"$NODE\", \"os\": \"$(sw_vers -productVersion)\", \"cpu\": \"$(sysctl -n machdep.cpu.brand_string)\", \"note\": \"Timings on this machine are not comparable with the hosted runner, which uses another Node version and another processor.\"}"

echo "== Core: full projection generation and Atlas boards, 5 samples, one process each =="
"$PY" "$STAGE/bench_core.py" --root "$CAND/repository" --samples 5 --out "$OUT/core.json" --environment "$ENV" 2>&1 | cut -c1-900
echo "core exit ${PIPESTATUS[0]}"

echo "== UI: Atlas home (graph and Topics model) and Notes and Shelves, 5 processes each =="
export TMPDIR="$OWN/tmp"
export NODE_PATH="$B/obsidian-ui/node_modules"
cd "$CAND/obsidian-ui" || exit 1
for lens in topics domains; do
  : > "$OUT/ui-$lens.samples"
  for n in 1 2 3 4 5; do
    "$NODE" "$STAGE/bench_ui.js" "$CAND/obsidian-ui" "$lens" 20 "$OUT/ui-$lens-$n.json" 2>&1 | tail -1 | tee -a "$OUT/ui-$lens.samples"
  done
  echo "exit $?"
done
/usr/bin/python3 - "$OUT" <<'EOF'
import json, statistics, sys, pathlib
out = pathlib.Path(sys.argv[1]); summary = {}
for lens in ("topics", "domains"):
    rows = [json.loads(p.read_text()) for p in sorted(out.glob(f"ui-{lens}-[1-5].json"))]
    cold = [r["cold_ms"]["first_open_including_first_render"] for r in rows]
    warm = [r["warm_ms"]["median"] for r in rows]
    summary[lens] = {"processes": len(rows), "cold_first_open_ms": {"samples": [round(x, 2) for x in cold], "median": round(statistics.median(cold), 2)},
                     "warm_render_ms": {"per_process_medians": [round(x, 3) for x in warm], "median_of_medians": round(statistics.median(warm), 3),
                                        "raw_renders": sum(len(r["warm_ms"]["raw"]) for r in rows)},
                     "workload": rows[0]["workload"], "environment": rows[0]["environment"]}
(out / "ui-summary.json").write_text(json.dumps(summary, indent=1) + "\n")
for lens, s in summary.items():
    print(lens, "cold first open ms", s["cold_first_open_ms"]["samples"], "| warm render ms median of medians", s["warm_render_ms"]["median_of_medians"], "| node", s["environment"]["node"], "| fixture", s["workload"]["fixture_snapshot"][7:19])
EOF
ls -la "$OUT" | awk '{print $5, $9}' | tail -16
echo "temp dirs left by the UI harness under the session-owned tmp: $(ls "$OWN/tmp" | wc -l | tr -d ' ')"
