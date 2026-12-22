#!/bin/bash
# Phase 0, step 0G: (1) the proof that the baseline pair was not written to,
# and (2) the protected values measured again and compared with the
# before-images. Read-only throughout, so it runs inside the sandbox on purpose:
# a command that tried to write into the baseline pair would fail here.
set -uo pipefail
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
P="$CAMP/evidence/protection"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
LIVE="$HOME/Desktop/semestercontext/LearningOS"
OUT=/private/tmp/los-consolidation-2026-12-21/.session-owned/out/protection
MARKER="$P/READONLY-MARKER"
mkdir -p "$OUT"
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
g() { git --no-optional-locks -C "$1" "${@:2}"; }
sha() { shasum -a 256 "$1" | cut -c1-64; }

PROOF="$OUT/baseline-readonly-proof.txt"
{
  echo "Proof that the baseline pair was not written to during Phase 0"
  echo "marker: $MARKER  (modified $(stat -f '%Sm' -t '%Y-%m-%d %H:%M:%S %Z' "$MARKER"))"
  echo "checked: $(date '+%Y-%m-%d %H:%M:%S %Z')"
  echo
  for side in repository obsidian-ui; do
    root="$B/$side"
    total=$(find "$root" | wc -l | tr -d ' ')
    files=$(find "$root" -type f | wc -l | tr -d ' ')
    newer=$(find "$root" -newer "$MARKER" -type f | wc -l | tr -d ' ')
    newer_ct=$(find "$root" -newerct "$(stat -f '%Sm' -t '%Y-%m-%d %H:%M:%S' "$MARKER")" -type f | wc -l | tr -d ' ')
    echo "$side"
    echo "  command: find $root -type f -newer $MARKER"
    echo "  entries checked: $total ($files regular files, ignored files and caches included)"
    echo "  regular files with a modification time newer than the marker: $newer"
    echo "  regular files with a status-change time newer than the marker: $newer_ct"
    find "$root" -newer "$MARKER" -type f | head -20 | sed 's/^/    /'
    echo "  git status --porcelain (with --no-optional-locks): [$(g "$root" status --porcelain -uall | tr '\n' ';')]"
    echo "  HEAD: $(g "$root" rev-parse HEAD)"
  done
  echo
  echo "The marker was created before any other Phase 0 work, at 2026-12-21 18:57:26 CET."
  echo "An empty git status is necessary but is not this proof; the file times above are."
} > "$PROOF"
cat "$PROOF" | sed "s|$HOME|~|g"

STATE="$OUT/final-state.txt"
{
  echo "Protected values measured at the end of Phase 0: $(date '+%Y-%m-%d %H:%M:%S %Z')"
  echo "core origin/main        $(g "$LIVE/repository" rev-parse origin/main)   expected 86124cfe8c33845ce9495f8f74c069b4fc8a430d"
  echo "ui origin/main          $(g "$LIVE/obsidian-ui" rev-parse origin/main)   expected 91b8ff80fdbdce21cd517fc1bfafa4de3ce46645"
  echo "core live HEAD          $(g "$LIVE/repository" rev-parse HEAD)   expected 86124cfe8c33845ce9495f8f74c069b4fc8a430d"
  echo "ui live HEAD            $(g "$LIVE/obsidian-ui" rev-parse HEAD)   expected 91b8ff80fdbdce21cd517fc1bfafa4de3ce46645"
  echo "core live implementation files changed (tools system tests .github Makefile requirements.lock pyproject.toml): [$(g "$LIVE/repository" status --porcelain -- tools system tests .github Makefile requirements.lock pyproject.toml | tr '\n' ';')]"
  echo "ui live implementation files changed (src scripts tests build.mjs package.json package-lock.json tsconfig.json .github): [$(g "$LIVE/obsidian-ui" status --porcelain -- src scripts tests build.mjs package.json package-lock.json tsconfig.json .github | tr '\n' ';')]"
  echo "core live HEAD symbolic: $(g "$LIVE/repository" symbolic-ref -q HEAD || echo detached)   ui: $(g "$LIVE/obsidian-ui" symbolic-ref -q HEAD || echo detached)"
  echo "baseline pair status: core [$(g "$B/repository" status --porcelain -uall | tr '\n' ';')] ui [$(g "$B/obsidian-ui" status --porcelain -uall | tr '\n' ';')]"
  echo "candidate pair: core $(g /private/tmp/los-consolidation-2026-12-21/repository rev-parse --abbrev-ref HEAD) $(g /private/tmp/los-consolidation-2026-12-21/repository rev-parse HEAD) status [$(g /private/tmp/los-consolidation-2026-12-21/repository status --porcelain | tr '\n' ';')]; ui $(g /private/tmp/los-consolidation-2026-12-21/obsidian-ui rev-parse HEAD) status [$(g /private/tmp/los-consolidation-2026-12-21/obsidian-ui status --porcelain | tr '\n' ';')]"
  echo
  echo "installed plugin digests (expected prefixes main.js 6ddd4122 styles.css 30b679b6 manifest.json 972d09e5 build-info.json b0cc941a; agentic-copilot main.js 84aa750e):"
  for f in learningos-ui/main.js learningos-ui/styles.css learningos-ui/manifest.json learningos-ui/build-info.json agentic-copilot/main.js; do
    printf '  %s  %s\n' "$(sha "$LIVE/repository/.obsidian/plugins/$f" | cut -c1-8)" "$f"; done
  echo "installed learningos-ui directory entries: $(ls "$LIVE/repository/.obsidian/plugins/learningos-ui" | tr '\n' ' ')"
  echo
  echo "hook settings (before-image in hooks-before.txt):"
  echo "  core core.hooksPath: $(g "$LIVE/repository" config --get core.hooksPath)"
  echo "  ui   core.hooksPath: $(g "$LIVE/obsidian-ui" config --get core.hooksPath)"
  echo "  core hooks dir: $(ls "$LIVE/repository/.git/hooks" | grep -v sample | tr '\n' ' ')| ui hooks dir: $(ls "$LIVE/obsidian-ui/.git/hooks" | grep -v sample | tr '\n' ' ')"
  echo "  candidate worktree core.hooksPath: $(g /private/tmp/los-consolidation-2026-12-21/repository config --get core.hooksPath)"
  echo
  echo "live academic state (observations only; change here is permitted and is not a stop):"
  echo "  knowledge/concepts.yaml $(sha "$LIVE/repository/knowledge/concepts.yaml" | cut -c1-8)   (18:57 CET: 81c785d3)"
  echo "  live canonical changes outside implementation files: $(g "$LIVE/repository" status --porcelain | grep -v -E '^.. (tools|system|tests|\.github)/' | wc -l | tr -d ' ') entries"
  echo "  live Atlas boards now: $(find "$LIVE/repository/boards/atlas" -type f | sed "s|$LIVE/repository/||" | tr '\n' ' ')"
} > "$STATE"
cat "$STATE" | sed "s|$HOME|~|g"
echo
echo "=== worktree lists: before-image against now ==="
for side in core ui; do
  if [ "$side" = core ]; then repo="$LIVE/repository"; before="$P/worktrees-core-before.txt"; else repo="$LIVE/obsidian-ui"; before="$P/worktrees-ui-before.txt"; fi
  g "$repo" worktree list > "$OUT/worktrees-$side-after.txt"
  echo "$side: before $(wc -l < "$before" | tr -d ' ') entries, now $(wc -l < "$OUT/worktrees-$side-after.txt" | tr -d ' ') entries"
  diff <(awk '{print $1}' "$before" | sed "s|$HOME|~|") <(awk '{print $1}' "$OUT/worktrees-$side-after.txt" | sed "s|$HOME|~|") | grep -E "^[<>]" | sed 's/^/   /'
done
