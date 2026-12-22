#!/bin/bash
# Phase 1, step 3: the one commit of Phase 1. It closes finding R1 of the review.
# Stages only the witness file, lets the commit hooks of the repository run, and
# records the commit. If a hook refuses the commit, the script stops. No hook is skipped.
set -uo pipefail

P1="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-1"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
W="$OWN/out/r1-commit"
F=tests/test_concept_topics_revise.py
WITNESS=4b67b859ae09b76c4d728ab533e350a3bf48ba8a

mkdir -p "$W"
cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL LOS_CI_BOOTSTRAP
export GIT_OPTIONAL_LOCKS=0
export PYTHONPYCACHEPREFIX="$OWN/pycache" RUFF_CACHE_DIR="$OWN/ruff-cache" MYPY_CACHE_DIR="$OWN/mypy-cache"

echo "== 0. the worktree is on the candidate branch, at WITNESS, with one file changed =="
[ "$(git rev-parse --abbrev-ref HEAD)" = "consolidation/knowledge-centric" ] || { echo "not on the candidate branch"; exit 1; }
[ "$(git rev-parse HEAD)" = "$WITNESS" ] || { echo "HEAD is not WITNESS"; exit 1; }
[ "$(git status --porcelain)" = " M $F" ] || { echo "the worktree holds another change: [$(git status --porcelain)]"; exit 1; }
echo "ok: HEAD $WITNESS, one file changed"
git diff --numstat | tee "$W/numstat-before-commit.txt"

echo "== 1. stage the one file =="
echo "staged before: [$(git diff --cached --name-only | tr '\n' ' ')]"
git add "$F" || exit 1
test "$(git diff --cached --name-only)" = "$F" || { echo "unexpected staged files"; exit 1; }
echo "staged now:    [$(git diff --cached --name-only | tr '\n' ' ')]"

echo "== 2. commit; the hooks run =="
git commit -F "$P1/evidence/run-scripts/r1-commit-message.txt" > "$W/commit.log" 2>&1
rc=$?
echo "commit exit $rc"
tail -12 "$W/commit.log"
test $rc -eq 0 || exit $rc

echo "== 3. the line of commits =="
SHA=$(git rev-parse HEAD)
echo "R1_COMMIT $SHA"
echo "branch $(git rev-parse --abbrev-ref HEAD)  parent $(git rev-parse HEAD~1)  files $(git show --stat --format= HEAD | wc -l | tr -d ' ')"
[ "$(git rev-parse HEAD~1)" = "$WITNESS" ] || { echo "the parent of the commit is not WITNESS"; exit 1; }
[ "$(git show --name-only --format= HEAD)" = "$F" ] || { echo "the commit changes another file"; exit 1; }
git show --numstat --format= HEAD | tee "$W/numstat-after-commit.txt"
git show --format='%an%n%s' --no-patch HEAD | tee "$W/r1-commit.txt"
echo "R1_COMMIT $SHA" >> "$W/r1-commit.txt"
echo "parent $WITNESS" >> "$W/r1-commit.txt"
git format-patch -1 HEAD --stdout > "$W/r1-commit.patch"
echo "worktree status after the commit hooks: [$(git status --porcelain | tr '\n' ';')]"
exit 0
