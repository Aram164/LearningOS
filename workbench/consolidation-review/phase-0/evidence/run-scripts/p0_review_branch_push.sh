#!/bin/bash
# Phase 0, Section 10: publish Phase 0 to the review branch without starting CI.
#   1. the remote review branch must not exist yet
#   2. one empty marker commit on a detached HEAD, on top of the candidate tip
#   3. push that commit to refs/heads/review/knowledge-centric; the pre-push hook runs
#   4. check the candidate branch out again
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
CAND=/private/tmp/los-consolidation-2026-12-21
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
CANDIDATE_TIP=ff1337b9266dbba0b1c8c7ca2251c28ff16ddb07
W="$CAMP/evidence/review-branch"
mkdir -p "$W"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$CAND/.session-owned/pycache" RUFF_CACHE_DIR="$CAND/.session-owned/ruff-cache"

echo "== 0. the candidate pair is clean and at the expected revisions =="
[ "$(git rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "not on the candidate branch"; exit 1; }
[ "$(git rev-parse HEAD)" = "$CANDIDATE_TIP" ] || { echo "candidate tip moved"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "candidate Core worktree is not clean"; exit 1; }
[ "$(git -C ../obsidian-ui rev-parse HEAD)" = "91b8ff80fdbdce21cd517fc1bfafa4de3ce46645" ] || { echo "candidate UI revision moved"; exit 1; }
[ -z "$(git -C ../obsidian-ui status --porcelain)" ] || { echo "candidate UI worktree is not clean"; exit 1; }
echo "ok: core $CANDIDATE_TIP, ui 91b8ff80, both clean"

echo "== 1. the remote review branch before the push =="
"$GH" api "repos/$REPO/branches/$BRANCH" > "$W/remote-branch-before.json" 2>&1
echo "branch query exit $? : $(head -c 160 "$W/remote-branch-before.json")"
grep -q "Branch not found" "$W/remote-branch-before.json" || { echo "the remote review branch exists or could not be queried; stopping before any commit"; exit 1; }

echo "== 2. the marker commit, on a detached HEAD =="
git checkout --detach > "$W/checkout.log" 2>&1 || { cat "$W/checkout.log"; exit 1; }
git commit --allow-empty -F "$STAGE/review-marker-message.txt" > "$W/marker-commit.log" 2>&1
echo "commit exit $? : $(tail -1 "$W/marker-commit.log" | cut -c1-150)"
MARKER_SHA="$(git rev-parse HEAD)"
echo "marker $MARKER_SHA  parent $(git rev-parse HEAD~1)  branch still at $(git rev-parse consolidation/knowledge-centric)"
git log -1 --format='%an <%ae>%n%s' | tee "$W/marker-commit.txt"
[ "$(git rev-parse HEAD~1)" = "$CANDIDATE_TIP" ] || { echo "marker is not on top of the candidate tip"; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" = "0" ] || { echo "marker commit is not empty"; exit 1; }

echo "== 3. push =="
DATE_PUSHED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
git push origin "HEAD:refs/heads/$BRANCH" > "$W/push.log" 2>&1
PUSH_RC=$?
echo "push exit $PUSH_RC at $DATE_PUSHED"; cut -c1-200 "$W/push.log"

echo "== 4. back on the candidate branch =="
git checkout consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
echo "candidate branch now at $(git rev-parse HEAD), status [$(git status --porcelain | tr '\n' ';')], HEAD is $(git rev-parse --abbrev-ref HEAD)"
printf 'candidate_tip %s\nmarker_commit %s\npushed_ref refs/heads/%s\npush_exit %s\npushed_at_utc %s\n' \
  "$CANDIDATE_TIP" "$MARKER_SHA" "$BRANCH" "$PUSH_RC" "$DATE_PUSHED" > "$W/review-branch-push.txt"
cat "$W/review-branch-push.txt"
exit $PUSH_RC
