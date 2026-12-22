#!/bin/bash
# Phase 0, step 0E, part A only, repeated once for a clean audit record: the
# comparator's test file, with every Python process audited into a fresh
# directory. Run outside the sandbox: the comparator adds and removes worktrees.
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
OUT="$OWN/out/compare-world"
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache" TZ=Europe/Berlin
cd "$CAND/repository" || exit 1
rm -rf "$OWN/side-audit-world" "$OWN/pytest-world"
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-world" LOS_SIDE_EXPECTED_REVISION=ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07 \
  "$PY" -m pytest -q tests/test_arch_world.py -p no:cacheprovider --basetemp "$OWN/pytest-world" \
  > "$OUT/pytest-test_arch_world.log" 2>&1 </dev/null
echo "pytest exit $?  $(tail -1 "$OUT/pytest-test_arch_world.log")"
"$PY" "$CAMP/tools/side_audit_summary.py" "$OWN/side-audit-world" "$CAND" > "$OUT/side-audit-test-file.json"; echo "audit exit $?"
/usr/bin/python3 -c "
import json,sys,collections
d=json.load(open(sys.argv[1])); print('audited processes:', d['processes_recorded'], d['verdict'])
print('from another tree:', d['processes_importing_from_another_tree'], '| cwd outside:', d['working_directories_outside_expected_tree'])
print('by location:', dict(collections.Counter('comparison worktree or clone' if '/pytest-world/' in k else k.split('/')[-2] + '/tools' for k in d['learning_os_imported_from'])))" "$OUT/side-audit-test-file.json"
echo "core worktree entries $(git --no-optional-locks -C "$HOME/Desktop/semestercontext/LearningOS/repository" worktree list | wc -l | tr -d ' '); candidate status [$(git --no-optional-locks status --porcelain | tr '\n' ';')]"
rm -rf "$OWN/pytest-world" "$OWN/side-audit-world"
grep -E "passed|skipped" "$OUT/pytest-test_arch_world.log" | tail -2
