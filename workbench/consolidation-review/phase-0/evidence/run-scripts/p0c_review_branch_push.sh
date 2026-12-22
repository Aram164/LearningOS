#!/bin/bash
# Phase 0, corrective pass: publish the pass to the review branch without starting CI.
# This is the second push to that branch. Aram chose a forced update of the review
# branch on 2026-12-22: the previous marker and the candidate tip are both children
# of ff1337b9, so the push cannot be a fast-forward. The force is limited:
#   1. the candidate pair is clean and at the expected revisions
#   2. the remote review branch exists and is at exactly the marker of the first push,
#      which must be an empty commit
#   3. one empty marker commit on a detached HEAD, on top of the candidate tip
#   4. push with --force-with-lease=refs/heads/<branch>:<previous marker>, so the
#      update happens only while the branch holds that commit; the pre-push hook runs
#   5. check the candidate branch out again
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
CAND=/private/tmp/los-consolidation-2026-12-21
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
CANDIDATE_TIP="${1:?candidate tip}"
PREVIOUS_MARKER="${2:?marker commit of the first push}"
W="$CAMP/evidence/review-branch"
mkdir -p "$W"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$CAND/.session-owned/pycache" RUFF_CACHE_DIR="$CAND/.session-owned/ruff-cache"

echo "== 0. the candidate pair is clean and at the expected revisions =="
[ "$(git rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "not on the candidate branch"; exit 1; }
[ "$(git rev-parse HEAD)" = "$CANDIDATE_TIP" ] || { echo "candidate tip is $(git rev-parse HEAD), not $CANDIDATE_TIP"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "candidate Core worktree is not clean"; exit 1; }
[ "$(git -C ../obsidian-ui rev-parse HEAD)" = "91b8ff80fdbdce21cd517fc1bfafa4de3ce46645" ] || { echo "candidate UI revision moved"; exit 1; }
[ -z "$(git -C ../obsidian-ui status --porcelain)" ] || { echo "candidate UI worktree is not clean"; exit 1; }
# The corrective commit must change tests only.
CHANGED_OUTSIDE_TESTS="$(git diff --name-only 86124cfe8c33845ce9495f8f74c069b4fc8a430d "$CANDIDATE_TIP" -- . ':!tests' | wc -l | tr -d ' ')"
[ "$CHANGED_OUTSIDE_TESTS" = "0" ] || { echo "the candidate changes $CHANGED_OUTSIDE_TESTS files outside tests/"; exit 1; }
echo "ok: core $CANDIDATE_TIP, ui 91b8ff80, both clean, files changed outside tests/ since the baseline: $CHANGED_OUTSIDE_TESTS"

echo "== 1. the remote review branch before the push =="
"$GH" api "repos/$REPO/branches/$BRANCH" --jq '.commit.sha' > "$W/remote-branch-before-corrective.txt" 2>&1
REMOTE_BEFORE="$(tail -1 "$W/remote-branch-before-corrective.txt")"
echo "remote $BRANCH is at: $REMOTE_BEFORE"
[ "$REMOTE_BEFORE" = "$PREVIOUS_MARKER" ] || { echo "the remote review branch is not at the marker of the first push; stopping before any commit"; exit 1; }
# The marker that is replaced must be empty, so that nothing but an empty commit leaves the branch.
[ "$(git show --stat --format= "$PREVIOUS_MARKER" | wc -l | tr -d ' ')" = "0" ] || { echo "the previous marker is not empty; stopping before any commit"; exit 1; }
# The parent of the previous marker must be in the history of the candidate tip, so no work leaves the branch.
git merge-base --is-ancestor "$(git rev-parse "$PREVIOUS_MARKER~1")" "$CANDIDATE_TIP" || { echo "the parent of the previous marker is not in the history of the candidate tip"; exit 1; }
echo "previous marker is empty, and its parent $(git rev-parse --short "$PREVIOUS_MARKER~1") is in the history of the candidate tip"

echo "== 2. the marker commit, on a detached HEAD =="
git checkout --detach > "$W/checkout-corrective.log" 2>&1 || { cat "$W/checkout-corrective.log"; exit 1; }
git commit --allow-empty -F "$STAGE/corrective-marker-message.txt" > "$W/marker-commit-corrective.log" 2>&1
echo "commit exit $? : $(tail -1 "$W/marker-commit-corrective.log" | cut -c1-150)"
MARKER_SHA="$(git rev-parse HEAD)"
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' | tee "$W/marker-commit-corrective.txt"
[ "$(git rev-parse HEAD~1)" = "$CANDIDATE_TIP" ] || { echo "marker is not on top of the candidate tip"; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" = "0" ] || { echo "marker commit is not empty"; exit 1; }

echo "== 3. push, replacing the previous empty marker on the review branch =="
DATE_PUSHED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
# The lease names the one commit the branch may be moved from. If the branch holds anything else, git refuses the push.
git push --force-with-lease="refs/heads/$BRANCH:$PREVIOUS_MARKER" origin "HEAD:refs/heads/$BRANCH" > "$W/push-corrective.log" 2>&1
PUSH_RC=$?
echo "push exit $PUSH_RC at $DATE_PUSHED"; cut -c1-200 "$W/push-corrective.log"

echo "== 4. back on the candidate branch =="
git checkout consolidation/knowledge-centric >> "$W/checkout-corrective.log" 2>&1
echo "candidate branch now at $(git rev-parse HEAD), status [$(git status --porcelain | tr '\n' ';')], HEAD is $(git rev-parse --abbrev-ref HEAD)"
printf 'candidate_tip %s\nprevious_marker %s\nmarker_commit %s\npushed_ref refs/heads/%s\npush_exit %s\npushed_at_utc %s\nforce_used yes, limited by a lease to the review branch and the previous marker, by the choice of Aram on 2026-12-22\n' \
  "$CANDIDATE_TIP" "$PREVIOUS_MARKER" "$MARKER_SHA" "$BRANCH" "$PUSH_RC" "$DATE_PUSHED" > "$W/review-branch-push-corrective.txt"
cat "$W/review-branch-push-corrective.txt"
exit $PUSH_RC
