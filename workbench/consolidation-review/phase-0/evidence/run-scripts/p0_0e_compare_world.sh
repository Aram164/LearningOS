#!/bin/bash
# Phase 0, step 0E: the repository's own world comparator.
#   A. its test file, run once, with every Python process audited
#   B. the tool run directly, six times, each output kept
# The comparator adds and removes worktrees of the production repository, so
# this script needs to run outside the sandbox. It records the worktree lists
# before and after.
set -uo pipefail

STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
LIVE_CORE="$HOME/Desktop/semestercontext/LearningOS/repository"
LIVE_UI="$HOME/Desktop/semestercontext/LearningOS/obsidian-ui"
OUT="$OWN/out/compare-world"

unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache" TZ=Europe/Berlin
rm -rf "$OUT" "$OWN/pytest-world" "$OWN/side-audit-world"
mkdir -p "$OUT"

list() { git --no-optional-locks -C "$1" worktree list --porcelain | awk '/^worktree /{w=$2} /^prunable/{print "prunable: " w}'; }
echo "== worktrees before =="
{ echo "core:"; list "$LIVE_CORE"; echo "ui:"; list "$LIVE_UI"; } | tee "$OUT/worktrees-before.txt"

echo "== A. tests/test_arch_world.py, every Python process audited =="
cd "$CAND/repository" || exit 1
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-world" LOS_SIDE_EXPECTED_REVISION=ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07 \
  "$PY" -m pytest -q tests/test_arch_world.py -p no:cacheprovider --basetemp "$OWN/pytest-world" \
  >> "$OUT/pytest-test_arch_world.log" 2>&1 </dev/null
echo "pytest (audited) exit $?  $(tail -1 "$OUT/pytest-test_arch_world.log")"

echo "== B. the comparator run directly =="
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-world" LOS_SIDE_EXPECTED_REVISION=ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07 \
  "$PY" "$STAGE/compare_world_controls.py" "$CAND/repository" "$OUT" "$OWN/compare-world-work" > "$OUT/controls.log" 2>&1 </dev/null
echo "controls exit $?"; cut -c1-200 "$OUT/controls.log" | tail -9

echo "== audit of every Python process =="
"$PY" "$CAMP/tools/side_audit_summary.py" "$OWN/side-audit-world" "$CAND" > "$OUT/side-audit.json"; echo "audit exit $?"
/usr/bin/python3 -c "
import json,sys
d=json.load(open(sys.argv[1])); print({k: d[k] for k in ('processes_recorded','verdict')}); print('code trees:', d['learning_os_imported_from']); print('outside:', d['processes_importing_from_another_tree'], d['working_directories_outside_expected_tree'])" "$OUT/side-audit.json"

echo "== worktrees after =="
{ echo "core:"; list "$LIVE_CORE"; echo "ui:"; list "$LIVE_UI"; } | tee "$OUT/worktrees-after.txt"
echo "core entries before $(git --no-optional-locks -C "$LIVE_CORE" worktree list | wc -l | tr -d ' ') after $(git --no-optional-locks -C "$LIVE_CORE" worktree list | wc -l | tr -d ' '); ui before $(git --no-optional-locks -C "$LIVE_UI" worktree list | wc -l | tr -d ' ') after $(git --no-optional-locks -C "$LIVE_UI" worktree list | wc -l | tr -d ' ')"
git --no-optional-locks -C "$LIVE_CORE" worktree list | sed "s|$HOME|~|" | cut -c1-150
echo "candidate status: [$(git --no-optional-locks status --porcelain | tr '\n' ';')]  baseline status: [$(git --no-optional-locks -C "$B/repository" status --porcelain | tr '\n' ';')]"
rm -rf "$OWN/pytest-world" "$OWN/compare-world-work"
echo "scratch removed; sizes kept: $(du -sh "$OUT" | cut -f1)"
