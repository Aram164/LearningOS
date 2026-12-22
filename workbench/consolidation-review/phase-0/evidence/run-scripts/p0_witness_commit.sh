#!/bin/bash
# Phase 0, step 0D: the single commit of Phase 0. Stages only the witness file,
# lets the repository's pre-commit gate run, and exports the commit as a patch
# and a bundle so that it survives outside the production object store.
set -uo pipefail

STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
W="$CAMP/evidence/witness"
F=tests/test_concept_topics_revise.py

cd "$CAND/repository" || exit 1
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL LOS_CI_BOOTSTRAP
export PYTHONPYCACHEPREFIX="$OWN/pycache" RUFF_CACHE_DIR="$OWN/ruff-cache"

echo "staged before: [$(git --no-optional-locks diff --cached --name-only | tr '\n' ' ')]"
git add "$F" || exit 1
echo "staged now:    [$(git --no-optional-locks diff --cached --name-only | tr '\n' ' ')]"
test "$(git --no-optional-locks diff --cached --name-only)" = "$F" || { echo "unexpected staged files"; exit 1; }

git commit -F "$STAGE/witness-commit-message.txt" > "$W/commit.log" 2>&1
rc=$?
echo "commit exit $rc"
tail -25 "$W/commit.log"
test $rc -eq 0 || exit $rc

SHA=$(git --no-optional-locks rev-parse HEAD)
echo "witness_commit_sha $SHA"
echo "branch $(git --no-optional-locks symbolic-ref --short HEAD)  parent $(git --no-optional-locks rev-parse HEAD~1)"
git --no-optional-locks show --stat --format='%an <%ae>%n%s' HEAD | head -6 | tee "$W/witness-commit.txt"
echo "witness_commit_sha $SHA" >> "$W/witness-commit.txt"

git --no-optional-locks format-patch -1 HEAD --stdout > "$W/witness-commit.patch"
git --no-optional-locks bundle create "$W/witness-commit.bundle" HEAD~1..HEAD 2>&1 | tail -1
git --no-optional-locks bundle verify "$W/witness-commit.bundle" 2>&1 | tail -2 | tee -a "$W/witness-commit.txt"
echo "worktree status after the commit hooks: [$(git --no-optional-locks status --porcelain | tr '\n' ';')]"
ls -la "$W" | awk '{print $5, $9}' | tail -12
