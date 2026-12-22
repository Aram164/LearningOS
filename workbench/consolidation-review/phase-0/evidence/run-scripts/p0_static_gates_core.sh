#!/bin/bash
# Phase 0, step 0B: Core static gates, run in the session-owned candidate
# worktree at the clean baseline revision. Caches and bytecode go to a
# session-owned directory; logs go to the campaign evidence folder.
set -uo pipefail

CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
VENV="$B/repository/.venv/bin"
LOGS="$CAMP/evidence/static-gates"
mkdir -p "$OWN/pycache" "$OWN/ruff-cache" "$OWN/mypy-cache"

cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache" RUFF_CACHE_DIR="$OWN/ruff-cache" MYPY_CACHE_DIR="$OWN/mypy-cache"
export PYTHONDONTWRITEBYTECODE=0

record() { # name, start, exit code
  local now; now=$(date '+%Y-%m-%dT%H:%M:%S%z')
  printf '{"gate":"%s","exit":%s,"seconds":%s,"finished":"%s","cwd":"%s","head":"%s"}\n' \
    "$1" "$3" "$(( $(date +%s) - $2 ))" "$now" "$CAND/repository" "$(git --no-optional-locks rev-parse HEAD)" >> "$LOGS/core-gates.jsonl"
  echo "$1: exit $3 ($(( $(date +%s) - $2 ))s)"
}
run() { # name, command...
  local name=$1; shift
  local start; start=$(date +%s)
  "$@" > "$LOGS/core-$name.log" 2>&1
  local rc=$?
  record "$name" "$start" "$rc"
}

: > "$LOGS/core-gates.jsonl"
run ruff            "$PY" -m ruff check tools tests
run lint-imports    "$VENV/lint-imports" --no-cache
run mypy            "$PY" -m mypy
run code-reachability "$PY" tools/code_reachability.py
run system-map      "$PY" tools/system_map.py --check
run doc-blocks      "$PY" tools/doc_blocks.py --check
run validate        "$PY" tools/validate.py --no-report
run warning-baseline "$PY" tools/warning_baseline.py --check

echo "candidate core porcelain after gates: $(git --no-optional-locks status --porcelain | wc -l | tr -d ' ')"
echo "baseline core porcelain after gates:  $(git --no-optional-locks -C "$B/repository" status --porcelain | wc -l | tr -d ' ')"
