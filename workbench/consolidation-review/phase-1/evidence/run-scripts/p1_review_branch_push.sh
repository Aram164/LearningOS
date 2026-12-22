#!/bin/bash
# Phase 1, step 5: publish Phase 0 and Phase 1 evidence to the review branch without starting CI.
# Aram approved one form of forced update for Phase 1 on 2026-12-22: a lease-limited
# push to review/knowledge-centric alone, from REVIEW_HEAD 4ea1af06. No other form is approved.
# Aram also authorized on 2026-12-22 the publication under workbench/consolidation-review/:
# the commit hook refused a top-level consolidation-review/ with TREE-UNDECLARED, and the
# tree contract declares workbench/ for published review documents and execution evidence.
#   1. the candidate pair is clean and at the expected revisions; the candidate differs
#      from CORE_BASE in tests only
#   2. the remote review branch is at exactly REVIEW_HEAD; that marker is empty and its
#      parent is WITNESS, which is in the history of the candidate tip
#   3. detached HEAD; copy $SCRATCH/review-line/consolidation-review/ to
#      workbench/consolidation-review/ in the worktree
#   4. stage, force-add ignored files inside workbench/consolidation-review/ only, commit
#      the evidence; the commit hook runs and is never skipped
#   5. one empty marker commit on top whose first message line ends in [skip ci]
#   6. push with --force-with-lease=refs/heads/<branch>:<previous marker>
#   7. return to consolidation/knowledge-centric; clean at R1_COMMIT; folder gone
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAND=/private/tmp/los-consolidation-2026-12-21
SCRATCH="$CAND/.session-owned"
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
CANDIDATE_TIP="${1:?candidate tip}"
PREVIOUS_MARKER="${2:?previous marker}"
WITNESS=4b67b859ae09b76c4d728ab533e350a3bf48ba8a
CORE_BASE=86124cfe8c33845ce9495f8f74c069b4fc8a430d
UI_BASE=91b8ff80fdbdce21cd517fc1bfafa4de3ce46645
SRC="$SCRATCH/review-line/consolidation-review"
PUBLISHED=workbench/consolidation-review
W="$SCRATCH/out/review-branch"
mkdir -p "$W"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$SCRATCH/pycache" RUFF_CACHE_DIR="$SCRATCH/ruff-cache" MYPY_CACHE_DIR="$SCRATCH/mypy-cache"

cleanup() {
  git checkout -f consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
  git reset -q
  rm -rf "$PUBLISHED"
}

echo "== 0. the candidate pair is clean and at the expected revisions =="
[ "$(git rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "not on the candidate branch"; exit 1; }
[ "$(git rev-parse HEAD)" = "$CANDIDATE_TIP" ] || { echo "candidate tip is $(git rev-parse HEAD), not $CANDIDATE_TIP"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "candidate Core worktree is not clean"; exit 1; }
[ "$(git -C ../obsidian-ui rev-parse HEAD)" = "$UI_BASE" ] || { echo "candidate UI revision moved"; exit 1; }
[ -z "$(git -C ../obsidian-ui status --porcelain)" ] || { echo "candidate UI worktree is not clean"; exit 1; }
[ "$(git rev-parse "$CANDIDATE_TIP~1")" = "$WITNESS" ] || { echo "the parent of the candidate tip is not WITNESS"; exit 1; }
CHANGED_OUTSIDE_TESTS="$(git diff --name-only "$CORE_BASE" "$CANDIDATE_TIP" -- . ':!tests' | wc -l | tr -d ' ')"
[ "$CHANGED_OUTSIDE_TESTS" = "0" ] || { echo "the candidate changes $CHANGED_OUTSIDE_TESTS files outside tests/"; exit 1; }
git diff --name-only "$CORE_BASE" "$CANDIDATE_TIP" > "$W/candidate-diff-names.txt"
[ -d "$SRC/phase-0" ] && [ -d "$SRC/phase-1" ] || { echo "the collected evidence folders are missing"; exit 1; }
[ -d workbench ] || { echo "workbench/ is missing"; exit 1; }
[ ! -e "$PUBLISHED" ] || { echo "$PUBLISHED already exists in the worktree"; exit 1; }
echo "ok: core $CANDIDATE_TIP, ui $UI_BASE, both clean, files changed outside tests/ since the baseline: $CHANGED_OUTSIDE_TESTS"
echo "ok: collected evidence: $(find "$SRC" -type f | wc -l | tr -d ' ') files; destination $PUBLISHED"

echo "== 1. the remote review branch before the push =="
"$GH" api "repos/$REPO/branches/$BRANCH" --jq '.commit.sha' > "$W/remote-branch-before.txt" 2>&1
REMOTE_BEFORE="$(tail -1 "$W/remote-branch-before.txt")"
echo "remote $BRANCH is at: $REMOTE_BEFORE"
[ "$REMOTE_BEFORE" = "$PREVIOUS_MARKER" ] || { echo "the remote review branch is not at the previous marker; stopping before any commit"; exit 1; }
[ "$(git show --stat --format= "$PREVIOUS_MARKER" | wc -l | tr -d ' ')" = "0" ] || { echo "the previous marker is not empty; stopping before any commit"; exit 1; }
[ "$(git rev-parse "$PREVIOUS_MARKER~1")" = "$WITNESS" ] || { echo "the parent of the previous marker is not WITNESS; stopping before any commit"; exit 1; }
git merge-base --is-ancestor "$(git rev-parse "$PREVIOUS_MARKER~1")" "$CANDIDATE_TIP" || { echo "the parent of the previous marker is not in the history of the candidate tip"; exit 1; }
echo "previous marker is empty, and its parent $(git rev-parse --short "$PREVIOUS_MARKER~1") is in the history of the candidate tip"

echo "== 2. the evidence commit and the marker commit, on a detached HEAD =="
git checkout --detach > "$W/checkout.log" 2>&1 || { cat "$W/checkout.log"; exit 1; }
cp -R "$SRC" "$CAND/repository/workbench/" || { echo "copy of the evidence failed"; cleanup; exit 1; }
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
  echo "the staged list differs from the copied list; stopping before any commit"
  cat "$W/staged-vs-copied.diff" | head -40
  cleanup
  exit 1
fi
echo "staged $(wc -l < "$W/staged-files.txt" | tr -d ' ') files, equal to the copied list; force-added $(wc -l < "$W/ignored-files.txt" | tr -d ' ') ignored files"

git commit -F "$STAGE/review-evidence-message.txt" > "$W/evidence-commit.log" 2>&1
EVIDENCE_RC=$?
echo "evidence commit exit $EVIDENCE_RC : $(tail -1 "$W/evidence-commit.log" | cut -c1-200)"
if [ $EVIDENCE_RC -ne 0 ]; then
  echo "the evidence commit was refused; stopping and returning to the candidate branch"
  tail -30 "$W/evidence-commit.log"
  cleanup
  exit 1
fi
EVIDENCE_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$CANDIDATE_TIP" ] || { echo "the evidence commit is not on top of the candidate tip"; cleanup; exit 1; }
OUTSIDE="$(git diff --name-only "$CANDIDATE_TIP" HEAD -- . ":!$PUBLISHED" | wc -l | tr -d ' ')"
[ "$OUTSIDE" = "0" ] || { echo "the evidence commit changes $OUTSIDE files outside $PUBLISHED"; cleanup; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" != "0" ] || { echo "the evidence commit is empty"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/evidence-commit.txt"
git show --stat --format= HEAD > "$W/evidence-commit-stat.txt"
echo "evidence commit $EVIDENCE_SHA  parent $(git rev-parse HEAD~1)"

git commit --allow-empty -F "$STAGE/review-marker-message.txt" > "$W/marker-commit.log" 2>&1
MARKER_RC=$?
echo "marker commit exit $MARKER_RC : $(tail -1 "$W/marker-commit.log" | cut -c1-200)"
if [ $MARKER_RC -ne 0 ]; then
  echo "the marker commit was refused; stopping and returning to the candidate branch"
  tail -30 "$W/marker-commit.log"
  cleanup
  exit 1
fi
MARKER_SHA="$(git rev-parse HEAD)"
[ "$(git rev-parse HEAD~1)" = "$EVIDENCE_SHA" ] || { echo "the marker is not on top of the evidence commit"; cleanup; exit 1; }
[ "$(git show --stat --format= HEAD | wc -l | tr -d ' ')" = "0" ] || { echo "the marker commit is not empty"; cleanup; exit 1; }
git log -1 --format=%B | head -1 | grep -q '\[skip ci\]$' || { echo "the first line of the marker message does not end in [skip ci]"; cleanup; exit 1; }
git log -1 --format='%an <%ae> | committer %cn <%ce>%n%s' > "$W/marker-commit.txt"
[ "$(git rev-parse consolidation/knowledge-centric)" = "$CANDIDATE_TIP" ] || { echo "the candidate branch moved"; cleanup; exit 1; }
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
echo "marker $MARKER_SHA  parent $EVIDENCE_SHA  branch still at $CANDIDATE_TIP"

echo "== 3. push, replacing the previous empty marker on the review branch =="
DATE_PUSHED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
# The lease names the one commit the branch may be moved from. If the branch holds anything else, git refuses the push.
git push --force-with-lease="refs/heads/$BRANCH:$PREVIOUS_MARKER" origin "HEAD:refs/heads/$BRANCH" > "$W/push.log" 2>&1
PUSH_RC=$?
DATE_PUSHED_END="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "push exit $PUSH_RC at $DATE_PUSHED (finished $DATE_PUSHED_END)"; cut -c1-200 "$W/push.log"

echo "== 4. back on the candidate branch =="
git checkout consolidation/knowledge-centric >> "$W/checkout.log" 2>&1
git reset -q
rm -rf "$PUBLISHED"
BRANCH_NOW="$(git rev-parse --abbrev-ref HEAD)"
HEAD_NOW="$(git rev-parse HEAD)"
STATUS_NOW="$(git status --porcelain | tr '\n' ';')"
FOLDER_STATE="absent"
[ -e "$PUBLISHED" ] && FOLDER_STATE="present"
UI_STATUS="$(git -C ../obsidian-ui status --porcelain | tr '\n' ';')"
echo "candidate branch now at $HEAD_NOW on $BRANCH_NOW, status [$STATUS_NOW], $PUBLISHED $FOLDER_STATE, ui status [$UI_STATUS]"
printf 'candidate_tip %s\nprevious_marker %s\nevidence_commit %s\nmarker_commit %s\npublished_path %s\npushed_ref refs/heads/%s\npush_exit %s\npushed_at_utc %s\npushed_finished_utc %s\nforce_used yes, limited by a lease to the review branch and the previous marker, by the choice of Aram on 2026-12-22\npublication_path_correction yes, workbench/consolidation-review/ authorized by Aram on 2026-12-22 because the tree contract declares workbench/ and the top-level folder was refused by the commit hook\ncandidate_branch_after %s\ncandidate_head_after %s\ncandidate_status_after [%s]\nconsolidation_review_folder_after %s\nui_status_after [%s]\n' \
  "$CANDIDATE_TIP" "$PREVIOUS_MARKER" "$EVIDENCE_SHA" "$MARKER_SHA" "$PUBLISHED" "$BRANCH" "$PUSH_RC" "$DATE_PUSHED" "$DATE_PUSHED_END" "$BRANCH_NOW" "$HEAD_NOW" "$STATUS_NOW" "$FOLDER_STATE" "$UI_STATUS" > "$W/review-branch-push.txt"
cat "$W/review-branch-push.txt"
[ "$BRANCH_NOW" = "consolidation/knowledge-centric" ] || exit 1
[ "$HEAD_NOW" = "$CANDIDATE_TIP" ] || exit 1
[ -z "$STATUS_NOW" ] || exit 1
[ "$FOLDER_STATE" = "absent" ] || exit 1
[ -z "$UI_STATUS" ] || exit 1
exit $PUSH_RC
