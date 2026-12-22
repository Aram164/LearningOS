#!/bin/bash
# Phase 1 closure: fast-forward publish updated Phase 0/Phase 1 evidence on top of
# 5cb5a404ce3a9ac3a82d4056d4af23aea619bbba to review/knowledge-centric without starting CI.
# No force push is used: 5cb5a404 is already on top of R1_COMMIT (086eaeb6).
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAND=/private/tmp/los-consolidation-2026-12-21
SCRATCH="$CAND/.session-owned"
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
CANDIDATE_TIP="${1:?candidate tip}"
PREVIOUS_MARKER="${2:?previous marker}"
UI_BASE=91b8ff80fdbdce21cd517fc1bfafa4de3ce46645
SRC="$SCRATCH/review-line/consolidation-review"
PUBLISHED=workbench/consolidation-review
W="$SCRATCH/out/review-branch-closure"
mkdir -p "$W"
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
[ "$(git -C ../obsidian-ui rev-parse HEAD)" = "$UI_BASE" ] || { echo "candidate UI revision moved"; exit 1; }
[ -z "$(git -C ../obsidian-ui status --porcelain)" ] || { echo "candidate UI worktree is not clean"; exit 1; }
[ -d "$SRC/phase-0" ] && [ -d "$SRC/phase-1" ] || { echo "collected evidence folders are missing"; exit 1; }
[ ! -e "$PUBLISHED" ] || { echo "$PUBLISHED already exists in the worktree"; exit 1; }
echo "ok: collected evidence $(find "$SRC" -type f | wc -l | tr -d ' ') files"

echo "== 1. verify remote review branch is at PREVIOUS_MARKER =="
"$GH" api "repos/$REPO/branches/$BRANCH" --jq '.commit.sha' > "$W/remote-branch-before-closure.txt" 2>&1
REMOTE_BEFORE="$(tail -1 "$W/remote-branch-before-closure.txt")"
echo "remote $BRANCH is at: $REMOTE_BEFORE"
[ "$REMOTE_BEFORE" = "$PREVIOUS_MARKER" ] || { echo "remote review branch is not at $PREVIOUS_MARKER; stopping"; exit 1; }
git merge-base --is-ancestor "$CANDIDATE_TIP" "$PREVIOUS_MARKER" || { echo "CANDIDATE_TIP is not an ancestor of PREVIOUS_MARKER"; exit 1; }

echo "== 2. checkout PREVIOUS_MARKER detached, update workbench/consolidation-review, commit & mark =="
git checkout --detach "$PREVIOUS_MARKER" > "$W/checkout.log" 2>&1 || { cat "$W/checkout.log"; exit 1; }
rm -rf "$PUBLISHED"
cp -R "$SRC" "$CAND/repository/workbench/" || { echo "copy failed"; cleanup; exit 1; }
git add -A "$PUBLISHED" > "$W/git-add.log" 2>&1
find "$PUBLISHED" -type f | sort > "$W/copied-files.txt"
# Force-add any ignored file inside $PUBLISHED only.
git -c core.quotepath=false ls-files --cached "$PUBLISHED" | sort > "$W/tracked-before-force.txt"
comm -23 "$W/copied-files.txt" "$W/tracked-before-force.txt" > "$W/ignored-files.txt"
if [ -s "$W/ignored-files.txt" ]; then
  while IFS= read -r f; do
    case "$f" in
      "$PUBLISHED"/*) git add -f "$f" >> "$W/git-add.log" 2>&1 ;;
      *) echo "refusing to force-add $f"; cleanup; exit 1 ;;
    esac
  done < "$W/ignored-files.txt"
fi
git -c core.quotepath=false ls-files --cached "$PUBLISHED" | sort > "$W/staged-tree-files.txt"
if ! diff -u "$W/copied-files.txt" "$W/staged-tree-files.txt" > "$W/staged-vs-copied.diff"; then
  echo "staged tree differs from copied list; stopping"
  cat "$W/staged-vs-copied.diff" | head -40
  cleanup
  exit 1
fi
OUTSIDE_STAGED="$(git diff --cached --name-only -- . ":!$PUBLISHED" | wc -l | tr -d ' ')"
[ "$OUTSIDE_STAGED" = "0" ] || { echo "staged changes outside $PUBLISHED"; cleanup; exit 1; }
echo "staged $(wc -l < "$W/staged-tree-files.txt" | tr -d ' ') files, force-added $(wc -l < "$W/ignored-files.txt" | tr -d ' ') ignored files"

git commit -F "$STAGE/review-closure-evidence-message.txt" > "$W/evidence-commit-closure.log" 2>&1
EVIDENCE_RC=$?
echo "evidence commit exit $EVIDENCE_RC : $(tail -1 "$W/evidence-commit-closure.log" | cut -c1-200)"
if [ $EVIDENCE_RC -ne 0 ]; then
  tail -30 "$W/evidence-commit-closure.log"
  cleanup
  exit 1
fi
EVIDENCE_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$PREVIOUS_MARKER" ] || { echo "evidence commit parent mismatch"; cleanup; exit 1; }
OUTSIDE="$(git diff --name-only "$CANDIDATE_TIP" HEAD -- . ":!$PUBLISHED" | wc -l | tr -d ' ')"
[ "$OUTSIDE" = "0" ] || { echo "diff outside $PUBLISHED vs candidate"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/evidence-commit-closure.txt"
git show --stat --format= HEAD > "$W/evidence-commit-closure-stat.txt"

git commit --allow-empty -F "$STAGE/review-closure-marker-message.txt" > "$W/marker-commit-closure.log" 2>&1
MARKER_RC=$?
echo "marker commit exit $MARKER_RC : $(tail -1 "$W/marker-commit-closure.log" | cut -c1-200)"
if [ $MARKER_RC -ne 0 ]; then
  tail -30 "$W/marker-commit-closure.log"
  cleanup
  exit 1
fi
MARKER_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$EVIDENCE_SHA" ] || { echo "marker parent mismatch"; cleanup; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" = "0" ] || { echo "marker not empty"; cleanup; exit 1; }
git log -1 --format=%B | head -1 | grep -q '\[skip ci\]$' || { echo "marker lacks [skip ci]"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/marker-commit-closure.txt"
[ "$(git rev-parse consolidation/knowledge-centric)" = "$CANDIDATE_TIP" ] || { echo "candidate branch moved"; cleanup; exit 1; }
{
  echo "candidate_tip $CANDIDATE_TIP"
  echo "previous_marker $PREVIOUS_MARKER"
  echo "evidence_commit $EVIDENCE_SHA"
  echo "evidence_parent $(git rev-parse "$EVIDENCE_SHA~1")"
  echo "marker_commit $MARKER_SHA"
  echo "marker_parent $(git rev-parse "$MARKER_SHA~1")"
  echo "marker_stat_lines $(git show --stat --format= "$MARKER_SHA" | wc -l | tr -d ' ')"
  echo "candidate_branch_at $(git rev-parse consolidation/knowledge-centric)"
  echo "published_path $PUBLISHED"
} > "$W/lineage-closure.txt"

echo "== 3. fast-forward push to review/knowledge-centric =="
DATE_PUSHED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
git push origin "HEAD:refs/heads/$BRANCH" > "$W/push-closure.log" 2>&1
PUSH_RC=$?
DATE_PUSHED_END="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "push exit $PUSH_RC at $DATE_PUSHED (finished $DATE_PUSHED_END)"; cut -c1-200 "$W/push-closure.log"

echo "== 4. return to consolidation/knowledge-centric =="
git checkout consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
git reset -q
rm -rf "$PUBLISHED"
BRANCH_NOW="$(git rev-parse --abbrev-ref HEAD)"
HEAD_NOW="$(git rev-parse HEAD)"
STATUS_NOW="$(git status --porcelain | tr '\n' ';')"
FOLDER_STATE="absent"
[ -e "$PUBLISHED" ] && FOLDER_STATE="present"
UI_STATUS="$(git -C ../obsidian-ui status --porcelain | tr '\n' ';')"
printf 'candidate_tip %s\nprevious_marker %s\nevidence_commit %s\nmarker_commit %s\npublished_path %s\npushed_ref refs/heads/%s\npush_exit %s\npushed_at_utc %s\npushed_finished_utc %s\nforce_used no, fast-forward on top of previous marker\ncandidate_branch_after %s\ncandidate_head_after %s\ncandidate_status_after [%s]\nconsolidation_review_folder_after %s\nui_status_after [%s]\n' \
  "$CANDIDATE_TIP" "$PREVIOUS_MARKER" "$EVIDENCE_SHA" "$MARKER_SHA" "$PUBLISHED" "$BRANCH" "$PUSH_RC" "$DATE_PUSHED" "$DATE_PUSHED_END" "$BRANCH_NOW" "$HEAD_NOW" "$STATUS_NOW" "$FOLDER_STATE" "$UI_STATUS" > "$W/review-branch-push-closure.txt"
cat "$W/review-branch-push-closure.txt"
[ "$BRANCH_NOW" = "consolidation/knowledge-centric" ] && [ "$HEAD_NOW" = "$CANDIDATE_TIP" ] && [ -z "$STATUS_NOW" ] && [ "$FOLDER_STATE" = "absent" ] && [ -z "$UI_STATUS" ] || exit 1
exit $PUSH_RC