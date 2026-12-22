#!/bin/bash
# Phase 0, step 0B: the one read-only download of hosted qualification artifacts
# that the Phase 0 authorization allows. Reads from GitHub; writes only inside
# the campaign evidence folder.
set -uo pipefail

GH=/opt/homebrew/bin/gh
CORE_REPO=Aram164/LearningOS
UI_REPO=Aram164/learningos-obsidian-ui
CAMP="$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-campaign/PHASE-0"
Q="$CAMP/evidence/qualification"
HOSTED="$Q/hosted"

mkdir -p "$HOSTED" "$Q/junit-in"
cd "$Q" || exit 1

echo "== run metadata (read-only) =="
for spec in "$CORE_REPO 50737461631" "$UI_REPO 50737455784" "$CORE_REPO 50737472704"; do
  set -- $spec
  "$GH" api "repos/$1/actions/runs/$2" \
    --jq '{id, name, path, event, head_branch, head_sha, status, conclusion, run_attempt, created_at, updated_at, repository: .repository.full_name}' \
    > "$HOSTED/run-$2.json" || { echo "run query failed: $2"; exit 1; }
  /usr/bin/python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(d['repository'], d['id'], d['conclusion'], 'attempt', d['run_attempt'], d['head_sha'][:12], d['updated_at'])" "$HOSTED/run-$2.json"
done

echo "== artifact metadata (read-only) =="
"$GH" api "repos/$CORE_REPO/actions/runs/50737472704/artifacts?per_page=100" \
  --jq '{total_count, artifacts: [.artifacts[] | {id, name, size_in_bytes, expired, digest, created_at}]}' \
  > "$HOSTED/artifacts-50737472704.json" || exit 1
"$GH" api "repos/$UI_REPO/actions/runs/50737455784/artifacts?per_page=100" \
  --jq '{total_count, artifacts: [.artifacts[] | {id, name, size_in_bytes, expired, digest, created_at}]}' \
  > "$HOSTED/artifacts-50737455784.json" || exit 1
/usr/bin/python3 - "$HOSTED" <<'EOF'
import json, sys, pathlib
hosted = pathlib.Path(sys.argv[1])
for path in sorted(hosted.glob("artifacts-*.json")):
    data = json.loads(path.read_text())
    for art in data["artifacts"]:
        print(f"  {path.name[10:-5]}  {art['id']}  {art['name']}  {art['size_in_bytes']} B  expired={art['expired']}  {(art.get('digest') or '')[:23]}")
EOF

echo "== download by artifact id =="
download() { # id name
  if [ -s "$HOSTED/$2.zip" ]; then echo "  already present: $2"; return 0; fi
  "$GH" api "repos/$CORE_REPO/actions/artifacts/$1/zip" > "$HOSTED/$2.zip.part" || { echo "  download failed: $2"; rm -f "$HOSTED/$2.zip.part"; return 1; }
  mv "$HOSTED/$2.zip.part" "$HOSTED/$2.zip"
  echo "  downloaded $2 ($1): $(stat -f %z "$HOSTED/$2.zip") bytes"
}
FAILED=0
for spec in "17411941887 junit-rest-0" "17411753811 junit-rest-1" "17412890499 junit-rest-2" \
            "17411273049 junit-witness-0" "17411781020 junit-witness-1" \
            "17412652121 junit-zz-0" "17413160748 junit-zz-1" "17412607381 junit-zz-2" "17412088116 junit-zz-3"; do
  set -- $spec
  download "$1" "$2" || FAILED=1
done
# The UI provenance artifact belongs to the UI repository.
if [ ! -s "$HOSTED/ui-ci-provenance.zip" ]; then
  if "$GH" api "repos/$UI_REPO/actions/artifacts/17419375374/zip" > "$HOSTED/ui-ci-provenance.zip.part"; then
    mv "$HOSTED/ui-ci-provenance.zip.part" "$HOSTED/ui-ci-provenance.zip"
    echo "  downloaded ui-ci-provenance (17419375374): $(stat -f %z "$HOSTED/ui-ci-provenance.zip") bytes"
  else
    echo "  download failed: ui-ci-provenance"; rm -f "$HOSTED/ui-ci-provenance.zip.part"; FAILED=1
  fi
fi
echo "download failures: $FAILED"

echo "== digests against the first review's record =="
/usr/bin/python3 - "$HOSTED" "$HOME/Desktop/semestercontext/outputs/2026-12-21-architecture-consolidation-review/evidence/hosted.json" <<'EOF'
import hashlib, json, sys, pathlib
hosted = pathlib.Path(sys.argv[1]); review = json.loads(pathlib.Path(sys.argv[2]).read_text())["artifacts"]
rows = []
for path in sorted(hosted.glob("*.zip")):
    name = path.name[:-4]
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    expected = review.get(name, {})
    rows.append({"artifact": name, "bytes": path.stat().st_size, "sha256": digest,
                 "review_digest": expected.get("digest"), "review_artifact_id": expected.get("id"),
                 "matches_first_review": digest == expected.get("digest") if expected else None})
    print(f"  {name:16} {digest[:23]}  review={str(expected.get('digest'))[:23]}  match={rows[-1]['matches_first_review']}")
(hosted / "download-digests.json").write_text(json.dumps(rows, indent=1) + "\n")
EOF

echo "== extract =="
for zip in "$HOSTED"/*.zip; do
  name="$(basename "$zip" .zip)"
  rm -rf "$HOSTED/$name"
  unzip -q -o "$zip" -d "$HOSTED/$name" || { echo "  unzip failed: $name"; FAILED=1; }
done
find "$HOSTED" -type f ! -name '*.zip' | sed "s|$HOSTED/||" | sort | while read -r f; do printf '  %9s  %s\n' "$(stat -f %z "$HOSTED/$f")" "$f"; done

echo "== merge the nine Linux JUnit files into one directory, as the hosted gate job does =="
rm -f "$Q"/junit-in/*.xml
find "$HOSTED" -name 'junit-*.xml' -type f -exec cp {} "$Q/junit-in/" \;
ls "$Q/junit-in"
echo "failed steps: $FAILED"
exit $FAILED
