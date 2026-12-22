#!/bin/bash
# Phase 0, Section 10, item 4: prove that the review-branch push started no
# workflow run. Read-only queries of the GitHub API; the answers are saved.
set -uo pipefail
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
GH=/opt/homebrew/bin/gh
REPO=Aram164/LearningOS
BRANCH=review/knowledge-centric
W="$CAMP/evidence/review-branch"
LABEL="${1:-check}"
mkdir -p "$W"
CHECKED="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
"$GH" api "repos/$REPO/branches/$BRANCH" --jq '{name, sha: .commit.sha, commit_message_first_line: (.commit.commit.message | split("\n")[0])}' > "$W/remote-branch-$LABEL.json" 2>&1
echo "remote branch: $(cat "$W/remote-branch-$LABEL.json" | cut -c1-260)"
"$GH" api "repos/$REPO/actions/runs?branch=$BRANCH&per_page=50" \
  --jq '{total_count, workflow_runs: [.workflow_runs[] | {id, name, event, status, conclusion, head_branch, head_sha: .head_sha[0:12], created_at}]}' > "$W/runs-on-branch-$LABEL.json" 2>&1
echo "workflow runs on the branch: $(cat "$W/runs-on-branch-$LABEL.json" | cut -c1-300)"
"$GH" api "repos/$REPO/actions/runs?head_sha=40c5abc56deba2c2e7df9c4cd106218e87f96d5e&per_page=50" \
  --jq '{total_count, workflow_runs: [.workflow_runs[] | {id, name, event, status, conclusion, head_branch}]}' > "$W/runs-for-commit-$LABEL.json" 2>&1
echo "workflow runs for the pushed commit: $(cat "$W/runs-for-commit-$LABEL.json" | cut -c1-300)"
# The most recent runs of any kind, to show that nothing new appeared anywhere.
"$GH" api "repos/$REPO/actions/runs?per_page=5" --jq '{total_count, newest: [.workflow_runs[] | {id, name, event, head_branch, head_sha: .head_sha[0:12], status, conclusion, created_at}]}' > "$W/newest-runs-$LABEL.json" 2>&1
echo "newest runs in the repository: $(cat "$W/newest-runs-$LABEL.json" | cut -c1-700)"
ON_BRANCH=$(/usr/bin/python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['total_count'])" "$W/runs-on-branch-$LABEL.json")
FOR_COMMIT=$(/usr/bin/python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['total_count'])" "$W/runs-for-commit-$LABEL.json")
printf 'checked_at_utc %s\nruns_on_branch %s\nruns_for_pushed_commit %s\n' "$CHECKED" "$ON_BRANCH" "$FOR_COMMIT" | tee "$W/no-ci-$LABEL.txt"
[ "$ON_BRANCH" = "0" ] && [ "$FOR_COMMIT" = "0" ] && echo "NO CI STARTED" || { echo "A RUN WAS FOUND"; exit 1; }
