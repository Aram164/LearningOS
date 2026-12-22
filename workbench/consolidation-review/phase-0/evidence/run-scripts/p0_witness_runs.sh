#!/bin/bash
# Phase 0, step 0D: run the witness test file at its original content and with the
# witness added. The second run records, from inside every Python process, which
# learning_os package that process imported.
set -uo pipefail

STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
F=tests/test_concept_topics_revise.py
W="$CAMP/evidence/witness"
CORE=86124cfe8c33845ce9495f8f74c069b4fc8a430d

mkdir -p "$W" "$OWN/wip"
cp "$STAGE/sitecustomize.py" "$STAGE/side_audit_summary.py" "$CAMP/tools/"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache" RUFF_CACHE_DIR="$OWN/ruff-cache" MYPY_CACHE_DIR="$OWN/mypy-cache"
cp "$F" "$OWN/wip/test_concept_topics_revise.new.py"

if [ "${1:-}" != "after-only" ]; then
echo "== BEFORE: original file at $CORE =="
git --no-optional-locks checkout HEAD -- "$F" || exit 1
test -z "$(git --no-optional-locks status --porcelain)" || { echo "worktree not clean at original"; exit 1; }
"$PY" -m pytest -q "$F" --basetemp "$OWN/pytest-before" -p no:cacheprovider > "$W/pytest-before.log" 2>&1
echo "before exit $?"
tail -1 "$W/pytest-before.log"
rm -rf "$OWN/pytest-before"
else
cp "$OWN/wip/test_concept_topics_revise.new.py" "$F"
fi

echo "== AFTER: with the witness, every Python process audited =="
cp "$OWN/wip/test_concept_topics_revise.new.py" "$F"
rm -rf "$OWN/side-audit-witness" "$OWN/pytest-after"
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-witness" LOS_SIDE_EXPECTED_REVISION="$CORE" \
  "$PY" -m pytest -q "$F" --basetemp "$OWN/pytest-after" -p no:cacheprovider > "$W/pytest-after.log" 2>&1
echo "after exit $?"
tail -1 "$W/pytest-after.log"
"$PY" "$CAMP/tools/side_audit_summary.py" "$OWN/side-audit-witness" "$CAND/repository" \
  > "$W/side-audit-after.json"
echo "side audit exit $?"
cat "$W/side-audit-after.json"
rm -rf "$OWN/pytest-after"

echo "== lint and types on the candidate tree =="
"$PY" -m ruff check tools tests > "$W/ruff-after.log" 2>&1; echo "ruff exit $?"
"$PY" -m mypy > "$W/mypy-after.log" 2>&1; echo "mypy exit $?"; tail -1 "$W/mypy-after.log"
echo "candidate status: [$(git --no-optional-locks status --porcelain | tr '\n' ';')]"
echo "diffstat: $(git --no-optional-locks diff --stat | tail -1)"
