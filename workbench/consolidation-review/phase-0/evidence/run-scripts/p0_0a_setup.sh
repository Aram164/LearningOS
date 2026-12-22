#!/bin/bash
# Phase 0, step 0A: campaign evidence folder, read-only marker, before-images,
# and the session-owned candidate worktree pair. Creates nothing else.
set -euo pipefail

CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
L="$HOME/Desktop/semestercontext/LearningOS"
CAND=/private/tmp/los-consolidation-2026-12-21
CORE=86124cfe8c33845ce9495f8f74c069b4fc8a430d
UI=91b8ff80fdbdce21cd517fc1bfafa4de3ce46645
P="$CAMP/evidence/protection"
G="git --no-optional-locks"

test ! -e "$CAND" || { echo "candidate folder already exists: $CAND" >&2; exit 1; }
test ! -e "$P/READONLY-MARKER" || { echo "marker already exists" >&2; exit 1; }

mkdir -p "$CAMP/tools" "$CAMP/inventory" "$CAMP/worlds" "$CAMP/benchmarks" "$CAMP/verification" \
         "$CAMP/evidence/protection" "$CAMP/evidence/qualification" "$CAMP/evidence/witness" \
         "$CAMP/evidence/review-branch" "$CAMP/evidence/static-gates"
touch "$P/READONLY-MARKER"
sleep 1
date "+marker created %Y-%m-%d %H:%M:%S %Z" | tee "$P/READONLY-MARKER.txt"

# ---- before-images (read-only queries) ----
$G -C "$L/repository" worktree list > "$P/worktrees-core-before.txt"
$G -C "$L/obsidian-ui" worktree list > "$P/worktrees-ui-before.txt"
{
  for r in repository obsidian-ui; do
    echo "== $r =="
    echo "core.hooksPath: $($G -C "$L/$r" config --show-origin --get core.hooksPath || echo '<unset>')"
    echo "extensions.worktreeConfig: $($G -C "$L/$r" config --get extensions.worktreeConfig || echo '<unset>')"
    echo "hooks dir entries (non-sample): $(ls "$L/$r/.git/hooks" | grep -v '\.sample$' | tr '\n' ' ')"
  done
} > "$P/hooks-before.txt"
{
  for f in main.js styles.css manifest.json build-info.json data.json; do
    printf '%s  learningos-ui/%s\n' "$(shasum -a 256 "$L/repository/.obsidian/plugins/learningos-ui/$f" | cut -d' ' -f1)" "$f"
  done
  printf '%s  agentic-copilot/main.js\n' "$(shasum -a 256 "$L/repository/.obsidian/plugins/agentic-copilot/main.js" | cut -d' ' -f1)"
} > "$P/installed-plugin-digests-before.txt"
(cd "$L/repository" && find boards -type f | sort) > "$P/live-boards-before.txt"
$G -C "$L/repository" status --porcelain -- tools system tests .github Makefile pyproject.toml requirements.lock .obsidian/plugins/learningos-ui \
  > "$P/live-implementation-porcelain-before.txt"
printf 'knowledge/concepts.yaml %s  observed %s\n' \
  "$(shasum -a 256 "$L/repository/knowledge/concepts.yaml" | cut -d' ' -f1)" "$(date '+%Y-%m-%dT%H:%M:%S%z')" \
  > "$P/live-canonical-observation.txt"

# ---- candidate worktree pair ----
mkdir -p "$CAND"
$G -C "$B/repository" worktree add -b consolidation/knowledge-centric "$CAND/repository" "$CORE" 2>&1 | tail -2
$G -C "$B/obsidian-ui" worktree add -b consolidation/knowledge-centric "$CAND/obsidian-ui" "$UI" 2>&1 | tail -2

# ---- interpreter for the candidate Core worktree ----
ln -s "$B/repository/.venv" "$CAND/repository/.venv"
if $G -C "$CAND/repository" check-ignore -q .venv; then
  VENV_MODE=symlink
else
  rm "$CAND/repository/.venv"
  mkdir -p "$CAND/repository/.venv/bin"
  printf '#!/bin/sh\nexec "%s/repository/.venv/bin/python" "$@"\n' "$B" > "$CAND/repository/.venv/bin/python"
  chmod +x "$CAND/repository/.venv/bin/python"
  VENV_MODE=wrapper
fi
echo "venv mode: $VENV_MODE"

# ---- verification ----
echo "candidate core: $($G -C "$CAND/repository" rev-parse HEAD) branch=$($G -C "$CAND/repository" symbolic-ref --short HEAD) porcelain=$($G -C "$CAND/repository" status --porcelain | wc -l | tr -d ' ')"
echo "candidate ui:   $($G -C "$CAND/obsidian-ui" rev-parse HEAD) branch=$($G -C "$CAND/obsidian-ui" symbolic-ref --short HEAD) porcelain=$($G -C "$CAND/obsidian-ui" status --porcelain | wc -l | tr -d ' ')"
echo "candidate venv prefix: $("$CAND/repository/.venv/bin/python" -c 'import sys; print(sys.prefix)')"
echo "baseline core porcelain: $($G -C "$B/repository" status --porcelain | wc -l | tr -d ' ')  baseline ui porcelain: $($G -C "$B/obsidian-ui" status --porcelain | wc -l | tr -d ' ')"
echo "worktree entries now: core=$($G -C "$L/repository" worktree list | wc -l | tr -d ' ') ui=$($G -C "$L/obsidian-ui" worktree list | wc -l | tr -d ' ')"
echo "$VENV_MODE" > "$P/candidate-venv-mode.txt"
