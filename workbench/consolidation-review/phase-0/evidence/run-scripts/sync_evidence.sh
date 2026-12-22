#!/bin/bash
# Phase 0: copy session-owned results into the campaign evidence folder, and
# remove what must not be kept: generated bodies of the real academic tree.
set -uo pipefail
STAGE="$(cd "$(dirname "$0")" && pwd)"
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
OUT=/private/tmp/los-consolidation-2026-12-21/.session-owned/out

mkdir -p "$CAMP/tools" "$CAMP/inventory" "$CAMP/verification" "$CAMP/worlds" "$CAMP/evidence/determinism" "$CAMP/evidence/static-gates"
cp -f "$STAGE"/diff_outputs.py "$STAGE"/sitecustomize.py "$STAGE"/side_audit_summary.py "$STAGE"/verify_hosted_archives.py \
      "$STAGE"/write_baseline_identity.py "$STAGE"/build_inventory.py "$STAGE"/write_verification.py \
      "$STAGE"/negative_control_evidence.py "$STAGE"/compare_world_controls.py "$CAMP/tools/"
cp -f "$STAGE"/equivalence-policy.json "$CAMP/verification/"
cp -f "$OUT"/inventory/semantic-authorities.json "$OUT"/inventory/manifest-field-consumers.json "$OUT"/inventory/dependency-graph.json \
      "$OUT"/inventory/ui-application-surface.txt "$CAMP/inventory/"
cp -f "$OUT"/verification/known-baseline-defects.json "$OUT"/verification/invariant-witness-map.json "$CAMP/verification/"
rm -rf "$CAMP/worlds/synthetic-rich" "$CAMP/worlds/synthetic-rich-materials"
cp -R "$OUT"/compare-world/worlds/synthetic-rich "$OUT"/compare-world/worlds/synthetic-rich-materials "$CAMP/worlds/"

D="$CAMP/evidence/determinism"
mkdir -p "$D/diff-outputs/first-run-policy-1"
for run in determinism baseline-vs-candidate control-wrong-revision; do
  mkdir -p "$D/diff-outputs/$run"
  for f in a/identity.json b/identity.json a/inventory.json b/inventory.json diff.json a.log b.log; do
    [ -f "$OUT/diff/$run/$f" ] && cp -f "$OUT/diff/$run/$f" "$D/diff-outputs/$run/$(echo "$f" | tr / _)"
  done
done
cp -f "$OUT"/diff-first-run/* "$D/diff-outputs/first-run-policy-1/"
cp -f "$OUT"/diff/control-wrong-code.log "$D/diff-outputs/control-wrong-code.log"
cp -f "$OUT"/diff/control-wrong-code/side/identity.json "$D/diff-outputs/control-wrong-code-identity.json"
cp -f "$OUT"/compare-world/*.txt "$OUT"/compare-world/*.json "$OUT"/compare-world/*.log "$D/"
rm -rf "$OUT/diff"
cp -f "$OUT"/static-gates/ui-check-host-surface.log "$CAMP/evidence/static-gates/"
echo "tools: $(ls "$CAMP/tools" | wc -l | tr -d ' ') files; inventory: $(ls "$CAMP/inventory" | wc -l | tr -d ' '); verification: $(ls "$CAMP/verification" | wc -l | tr -d ' '); worlds: $(ls "$CAMP/worlds" | tr '\n' ' ')"
echo "determinism evidence: $(find "$D" -type f | wc -l | tr -d ' ') files, $(du -sh "$D" | cut -f1)"
echo "worlds size: $(du -sh "$CAMP/worlds" | cut -f1); session-owned out now $(du -sh "$OUT" | cut -f1)"
find "$D" -type f | sed "s|$D/||" | sort | tr '\n' ' ' | cut -c1-1500
