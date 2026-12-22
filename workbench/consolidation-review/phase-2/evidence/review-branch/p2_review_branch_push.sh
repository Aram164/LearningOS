#!/bin/bash
# Phase 2 publication (P2-PUB): publish Phase 0, Phase 1, and Phase 2 evidence
# onto review/knowledge-centric without starting CI, using Aram's explicitly
# authorized lease-limited forced push referencing e2a2ad759c85c6a9b907031b4525506af97fcd12.
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAND=/private/tmp/los-consolidation-2026-12-21
SCRATCH="$CAND/.session-owned"
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
CANDIDATE_TIP="${1:-d4060954557a226d1e19290a3e2a642a3e1d8705}"
PREVIOUS_MARKER="${2:-e2a2ad759c85c6a9b907031b4525506af97fcd12}"
UI_TIP=db61f240a74a8ba530ca79138165afcb3479f739
R1_COMMIT=086eaeb6ff48b82105ebef07d19dc9330ce39b1a
CORE_BASE=86124cfe8c33845ce9495f8f74c069b4fc8a430d
SRC="$SCRATCH/review-line/consolidation-review"
PUBLISHED=workbench/consolidation-review
W="$SCRATCH/out/review-branch"
mkdir -p "$W" "$SCRATCH/pycache" "$SCRATCH/ruff-cache" "$SCRATCH/mypy-cache"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$SCRATCH/pycache" RUFF_CACHE_DIR="$SCRATCH/ruff-cache" MYPY_CACHE_DIR="$SCRATCH/mypy-cache"

cleanup() {
  git checkout -f consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
  git reset -q
  rm -rf "$PUBLISHED"
}

echo "== 0. check candidate pair and collected evidence =="
[ "$(git rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "not on candidate branch"; exit 1; }
[ "$(git rev-parse HEAD)" = "$CANDIDATE_TIP" ] || { echo "candidate tip is $(git rev-parse HEAD), not $CANDIDATE_TIP"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "candidate Core worktree is not clean"; exit 1; }
[ -L "$CAND/repository/.venv" ] || { echo ".venv link missing"; exit 1; }
[ "$(git -C ../obsidian-ui rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "UI not on candidate branch"; exit 1; }
[ "$(git -C ../obsidian-ui rev-parse HEAD)" = "$UI_TIP" ] || { echo "candidate UI tip is $(git -C ../obsidian-ui rev-parse HEAD), not $UI_TIP"; exit 1; }
[ -z "$(git -C ../obsidian-ui status --porcelain)" ] || { echo "candidate UI worktree is not clean"; exit 1; }
git merge-base --is-ancestor "$R1_COMMIT" "$CANDIDATE_TIP" || { echo "R1_COMMIT is not an ancestor of CANDIDATE_TIP"; exit 1; }
git diff --name-only "$CORE_BASE" "$CANDIDATE_TIP" > "$W/candidate-diff-names.txt"
[ -d "$SRC/phase-0" ] && [ -d "$SRC/phase-1" ] && [ -d "$SRC/phase-2" ] || { echo "collected evidence folders are missing"; exit 1; }
[ -d workbench ] || { echo "workbench/ is missing"; exit 1; }
[ ! -e "$PUBLISHED" ] || { echo "$PUBLISHED already exists in the worktree"; exit 1; }
echo "ok: core $CANDIDATE_TIP, ui $UI_TIP, both clean"
echo "ok: collected evidence: $(find "$SRC" -type f | wc -l | tr -d ' ') files; destination $PUBLISHED"

echo "== 1. verify remote review branch before the push =="
"$GH" api "repos/$REPO/branches/$BRANCH" --jq '.commit.sha' > "$W/remote-branch-before.txt" 2>&1
REMOTE_BEFORE="$(tail -1 "$W/remote-branch-before.txt")"
echo "remote $BRANCH is at: $REMOTE_BEFORE"
[ "$REMOTE_BEFORE" = "$PREVIOUS_MARKER" ] || { echo "remote review branch is not at $PREVIOUS_MARKER; stopping"; exit 1; }
[ "$(git show --stat --format= "$PREVIOUS_MARKER" | wc -l | tr -d ' ')" = "0" ] || { echo "previous marker is not empty; stopping"; exit 1; }
COMMON_BASE="$(git merge-base "$PREVIOUS_MARKER" "$CANDIDATE_TIP")"
[ "$COMMON_BASE" = "$R1_COMMIT" ] || { echo "expected common ancestor $R1_COMMIT, got $COMMON_BASE"; exit 1; }
echo "previous marker is empty, common base with candidate tip is $COMMON_BASE"

echo "== 2. commit evidence and marker on detached HEAD =="
git checkout --detach "$CANDIDATE_TIP" > "$W/checkout.log" 2>&1 || { cat "$W/checkout.log"; exit 1; }
cp -R "$SRC" "$CAND/repository/workbench/" || { echo "copy of evidence failed"; cleanup; exit 1; }
git add "$PUBLISHED" > "$W/git-add.log" 2>&1
find "$PUBLISHED" -type f | sort > "$W/copied-files.txt"
git -c core.quotepath=false diff --cached --name-only | sort > "$W/staged-files-before-force.txt"
comm -23 "$W/copied-files.txt" "$W/staged-files-before-force.txt" > "$W/ignored-files.txt"
if [ -s "$W/ignored-files.txt" ]; then
  while IFS= read -r f; do
    case "$f" in
      "$PUBLISHED"/*) git add -f "$f" >> "$W/git-add.log" 2>&1 ;;
      *) echo "refusing to force-add $f"; cleanup; exit 1 ;;
    esac
  done < "$W/ignored-files.txt"
fi
git -c core.quotepath=false diff --cached --name-only | sort > "$W/staged-files.txt"
if ! diff -u "$W/copied-files.txt" "$W/staged-files.txt" > "$W/staged-vs-copied.diff"; then
  echo "staged list differs from copied list; stopping before any commit"
  cat "$W/staged-vs-copied.diff" | head -40
  cleanup
  exit 1
fi
OUTSIDE_STAGED="$(git diff --cached --name-only -- . ":!$PUBLISHED" | wc -l | tr -d ' ')"
[ "$OUTSIDE_STAGED" = "0" ] || { echo "staged $OUTSIDE_STAGED files outside $PUBLISHED"; cleanup; exit 1; }
echo "staged $(wc -l < "$W/staged-files.txt" | tr -d ' ') files, force-added $(wc -l < "$W/ignored-files.txt" | tr -d ' ') ignored files"

git commit -F "$STAGE/review-evidence-message.txt" > "$W/evidence-commit.log" 2>&1
EVIDENCE_RC=$?
echo "evidence commit exit $EVIDENCE_RC : $(tail -1 "$W/evidence-commit.log" | cut -c1-200)"
if [ $EVIDENCE_RC -ne 0 ]; then
  echo "evidence commit refused; returning to candidate branch"
  tail -30 "$W/evidence-commit.log"
  cleanup
  exit 1
fi
EVIDENCE_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$CANDIDATE_TIP" ] || { echo "evidence commit parent mismatch"; cleanup; exit 1; }
OUTSIDE="$(git diff --name-only "$CANDIDATE_TIP" HEAD -- . ":!$PUBLISHED" | wc -l | tr -d ' ')"
[ "$OUTSIDE" = "0" ] || { echo "evidence commit changes $OUTSIDE files outside $PUBLISHED"; cleanup; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" != "0" ] || { echo "evidence commit is empty"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/evidence-commit.txt"
git show --stat --format= HEAD > "$W/evidence-commit-stat.txt"
echo "evidence commit $EVIDENCE_SHA parent $(git rev-parse HEAD~1)"

git commit --allow-empty -F "$STAGE/review-marker-message.txt" > "$W/marker-commit.log" 2>&1
MARKER_RC=$?
echo "marker commit exit $MARKER_RC : $(tail -1 "$W/marker-commit.log" | cut -c1-200)"
if [ $MARKER_RC -ne 0 ]; then
  echo "marker commit refused; returning to candidate branch"
  tail -30 "$W/marker-commit.log"
  cleanup
  exit 1
fi
MARKER_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$EVIDENCE_SHA" ] || { echo "marker parent mismatch"; cleanup; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" = "0" ] || { echo "marker commit is not empty"; cleanup; exit 1; }
git log -1 --format=%B | head -1 | grep -q '\[skip ci\]$' || { echo "marker first line lacks [skip ci]"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/marker-commit.txt"
[ "$(git rev-parse consolidation/knowledge-centric)" = "$CANDIDATE_TIP" ] || { echo "candidate branch moved"; cleanup; exit 1; }
{
  echo "candidate_tip $CANDIDATE_TIP"
  echo "evidence_commit $EVIDENCE_SHA"
  echo "evidence_parent $(git rev-parse "$EVIDENCE_SHA~1")"
  echo "marker_commit $MARKER_SHA"
  echo "marker_parent $(git rev-parse "$MARKER_SHA~1")"
  echo "marker_stat_lines $(git show --stat --format= "$MARKER_SHA" | wc -l | tr -d ' ')"
  echo "candidate_branch_at $(git rev-parse consolidation/knowledge-centric)"
  echo "published_path $PUBLISHED"
} > "$W/lineage.txt"
echo "marker $MARKER_SHA parent $EVIDENCE_SHA branch still at $CANDIDATE_TIP"

echo "== 3. lease-limited push to review/knowledge-centric =="
DATE_PUSHED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
git push --force-with-lease="refs/heads/$BRANCH:$PREVIOUS_MARKER" origin "HEAD:refs/heads/$BRANCH" > "$W/push.log" 2>&1
PUSH_RC=$?
DATE_PUSHED_END="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "push exit $PUSH_RC at $DATE_PUSHED (finished $DATE_PUSHED_END)"; cut -c1-200 "$W/push.log"

echo "== 4. return to consolidation/knowledge-centric =="
git checkout consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
git reset -q
rm -rf "$PUBLISHED"
BRANCH_NOW="$(git rev-parse --abbrev-ref HEAD)"
HEAD_NOW="$(git rev-parse HEAD)"
STATUS_NOW="$(git status --porcelain | tr '\n' ';')"
FOLDER_STATE="absent"
[ -e "$PUBLISHED" ] && FOLDER_STATE="present"
UI_HEAD_NOW="$(git -C ../obsidian-ui rev-parse HEAD)"
UI_STATUS="$(git -C ../obsidian-ui status --porcelain | tr '\n' ';')"
echo "candidate branch now at $HEAD_NOW on $BRANCH_NOW, status [$STATUS_NOW], $PUBLISHED $FOLDER_STATE, ui $UI_HEAD_NOW status [$UI_STATUS]"
printf 'candidate_tip %s\nui_tip %s\nprevious_marker %s\nevidence_commit %s\nmarker_commit %s\npublished_path %s\npushed_ref refs/heads/%s\npush_exit %s\npushed_at_utc %s\npushed_finished_utc %s\nforce_used yes, lease-limited to refs/heads/review/knowledge-centric:%s as explicitly authorized by Aram\ncandidate_branch_after %s\ncandidate_head_after %s\ncandidate_status_after [%s]\nconsolidation_review_folder_after %s\nui_head_after %s\nui_status_after [%s]\n' \
  "$CANDIDATE_TIP" "$UI_TIP" "$PREVIOUS_MARKER" "$EVIDENCE_SHA" "$MARKER_SHA" "$PUBLISHED" "$BRANCH" "$PUSH_RC" "$DATE_PUSHED" "$DATE_PUSHED_END" "$PREVIOUS_MARKER" "$BRANCH_NOW" "$HEAD_NOW" "$STATUS_NOW" "$FOLDER_STATE" "$UI_HEAD_NOW" "$UI_STATUS" > "$W/review-branch-push.txt"
cat "$W/review-branch-push.txt"
[ "$BRANCH_NOW" = "consolidation/knowledge-centric" ] || exit 1
[ "$HEAD_NOW" = "$CANDIDATE_TIP" ] || exit 1
[ -z "$STATUS_NOW" ] || exit 1
[ "$FOLDER_STATE" = "absent" ] || exit 1
[ "$UI_HEAD_NOW" = "$UI_TIP" ] || exit 1
[ -z "$UI_STATUS" ] || exit 1
exit $PUSH_RC
