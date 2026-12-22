#!/bin/bash
# Run ONE test file of the candidate Core worktree and record, from inside
# every Python process, which learning_os package it imported.
#
#   run_one_test_file.sh TEST_FILE LABEL EXPECTED_REVISION [KEYWORD]
#
# TEST_FILE is relative to the root of the candidate Core worktree. The log
# and the audit go to the session's scratch folder, under out/LABEL. Nothing
# is written into the candidate worktree or into the baseline pair. The
# disposable test folder is removed at the end.
#
# Set the three cache variables (PYTHONPYCACHEPREFIX, RUFF_CACHE_DIR,
# MYPY_CACHE_DIR) before you call this only if other commands share the shell;
# this script sets them for its own commands.
set -uo pipefail
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
FILE="$1"; LABEL="$2"; EXPECTED="$3"
OUT="$OWN/out/$LABEL"
mkdir -p "$OUT" "$OWN/pycache" "$OWN/ruff-cache" "$OWN/mypy-cache"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache" RUFF_CACHE_DIR="$OWN/ruff-cache" MYPY_CACHE_DIR="$OWN/mypy-cache"
rm -rf "$OWN/side-audit-$LABEL" "$OWN/pytest-$LABEL"
git --no-optional-locks rev-parse HEAD > "$OUT/tree-head.txt"
git --no-optional-locks status --porcelain > "$OUT/tree-status.txt"
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-$LABEL" LOS_SIDE_EXPECTED_REVISION="$EXPECTED" \
  "$PY" -m pytest -q -rA "$FILE" ${4:+-k "$4"} --basetemp "$OWN/pytest-$LABEL" -p no:cacheprovider > "$OUT/pytest.log" 2>&1
CODE=$?
echo "pytest exit $CODE"
grep -E "^(PASSED|FAILED|ERROR|SKIPPED) " "$OUT/pytest.log" | cut -c1-200
tail -1 "$OUT/pytest.log"
"$PY" "$CAMP/tools/side_audit_summary.py" "$OWN/side-audit-$LABEL" "$CAND/repository" > "$OUT/side-audit.json" 2>&1
echo "side audit exit $? : $(head -c 600 "$OUT/side-audit.json")"
rm -rf "$OWN/pytest-$LABEL"
echo "tree status after the run: [$(git --no-optional-locks status --porcelain | tr '\n' ';')]"
exit $CODE
