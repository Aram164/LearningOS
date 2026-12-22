#!/bin/bash
# Phase 0, step 0E, part B only: the world comparator run directly, six times,
# each output kept. Run outside the sandbox: the comparator adds and removes
# worktrees of the production repository.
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

list() { git --no-optional-locks -C "$1" worktree list --porcelain | awk '/^worktree /{w=$2} /^prunable/{print "prunable: " w}'; }
{ echo "core:"; list "$LIVE_CORE"; echo "ui:"; list "$LIVE_UI"; } > "$OUT/worktrees-before-b.txt"
cd "$CAND/repository" || exit 1
rm -rf "$OWN/compare-world-work"
cp -f "$OWN/out/compare-world/side-audit.json" "$OWN/out/compare-world/side-audit-test-file.json" 2>/dev/null; rm -rf "$OWN/side-audit-world"
PYTHONPATH="$CAMP/tools" LOS_SIDE_AUDIT_DIR="$OWN/side-audit-world" LOS_SIDE_EXPECTED_REVISION=ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07 \
  "$PY" "$STAGE/compare_world_controls.py" "$CAND/repository" "$OUT" "$OWN/compare-world-work" > "$OUT/controls.log" 2>&1 </dev/null
echo "controls exit $?"; tail -9 "$OUT/controls.log" | cut -c1-230
"$PY" "$CAMP/tools/side_audit_summary.py" "$OWN/side-audit-world" "$CAND" > "$OUT/side-audit.json"; echo "audit exit $?"
/usr/bin/python3 -c "
import json,sys
d=json.load(open(sys.argv[1])); print('audited processes:', d['processes_recorded'], d['verdict']); print('from another tree:', d['processes_importing_from_another_tree'], '| cwd outside:', d['working_directories_outside_expected_tree'])
import collections
roots=collections.Counter('/'.join(k.split('/')[:6]) for k in d['learning_os_imported_from'])
print('code tree roots:', dict(roots)); print('per tree:', d['learning_os_imported_from'])" "$OUT/side-audit.json" | cut -c1-900
{ echo "core:"; list "$LIVE_CORE"; echo "ui:"; list "$LIVE_UI"; } > "$OUT/worktrees-after-b.txt"
echo "core entries $(git --no-optional-locks -C "$LIVE_CORE" worktree list | wc -l | tr -d ' '), ui entries $(git --no-optional-locks -C "$LIVE_UI" worktree list | wc -l | tr -d ' ')"
echo "candidate status [$(git --no-optional-locks status --porcelain | tr '\n' ';')] baseline status [$(git --no-optional-locks -C "$B/repository" status --porcelain | tr '\n' ';')] live core status [$(git --no-optional-locks -C "$LIVE_CORE" status --porcelain -- tools system tests .github | tr '\n' ';')]"
rm -rf "$OWN/compare-world-work"
echo "scratch removed; kept: $(du -sh "$OUT" | cut -f1)"; find "$OUT" -type f | sed "s|$OUT/||" | sort | head -30
