#!/bin/bash
# Phase 0, corrective pass: the output comparison with the revised tool and policy revision 3.
# Runs inside the sandbox on purpose: a process that tried to write into the baseline pair would fail there.
#   1  two processes build the same tree twice            -> must be identical
#   2  baseline pair against the candidate worktree      -> only values a rule proves may differ
#   3  a side with a wrong expected revision              -> must be refused
#   4  a side that imports another tree's code            -> must be refused
set -uo pipefail

STAGE="$(cd "$(dirname "$0")" && pwd)"
B="$HOME/Desktop/semestercontext/outputs/2026-12-21-final-consolidation"
CAND=/private/tmp/los-consolidation-2026-12-21
OWN="$CAND/.session-owned"
PY="$B/repository/.venv/bin/python"
CORE=86124cfe8c33845ce9495f8f74c069b4fc8a430d
WITNESS="$1"
TOOL="$OWN/out/tools/diff_outputs.py"
POLICY="$OWN/out/verification/equivalence-policy.json"
OUT="$OWN/out/diff"

mkdir -p "$OUT"
unset GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
export PYTHONPYCACHEPREFIX="$OWN/pycache"

run() { # label, then the tool's arguments
  local label="$1"; shift
  rm -rf "$OUT/$label" "$OUT/$label.log"
  local started=$SECONDS
  "$PY" "$TOOL" "$@" --out "$OUT/$label" --policy "$POLICY" > "$OUT/$label.log" 2>&1
  local rc=$?
  printf '%-26s exit %s  %3ss  %s\n' "$label" "$rc" "$((SECONDS - started))" "$(tail -1 "$OUT/$label.log" | cut -c1-150)"
  return $rc
}

echo "== 1. determinism: the candidate tree built by two processes =="
run determinism --a "$CAND/repository" "$WITNESS" --b "$CAND/repository" "$WITNESS"; D=$?

echo "== 2. baseline pair against candidate worktree =="
run baseline-vs-candidate --a "$B/repository" "$CORE" --b "$CAND/repository" "$WITNESS"; C=$?

echo "== 3. control: wrong expected revision =="
run control-wrong-revision --a "$CAND/repository" "$WITNESS" --b "$CAND/repository" "$CORE"; R=$?
tail -1 "$OUT/control-wrong-revision/b.log" | cut -c1-400

echo "== 4. control: a side that imports another tree's code =="
# The side is told its tree is the candidate, but the baseline's code is placed first on its path.
rm -rf "$OUT/control-wrong-code"
PYTHONPATH="$B/repository/tools" "$PY" "$TOOL" --side "$CAND/repository" "$WITNESS" "$OUT/control-wrong-code/side" --policy "$POLICY" > "$OUT/control-wrong-code.log" 2>&1; W=$?
echo "control-wrong-code exit $W: $(tail -1 "$OUT/control-wrong-code.log" | cut -c1-400)"

echo "== results =="
echo "determinism exit $D | baseline-vs-candidate exit $C | wrong-revision exit $R | wrong-code exit $W"
echo "outputs per side: $(python3 -c "import json; print(len(json.load(open('$OUT/determinism/a/inventory.json'))))")"
echo "what differs between the trees:"
python3 - "$OUT/baseline-vs-candidate/diff.json" <<'EOF'
import json, sys
report = json.load(open(sys.argv[1]))
for row in report["changed"]:
    if "leaves" in row:
        for leaf in row["leaves"]:
            print(f"  {row['path']}{leaf['path']}  explained={leaf['explained']}  a={str(leaf['a'])[:20]}  b={str(leaf['b'])[:20]}")
    else:
        print(f"  {row['path']} differs in its text, which is not JSON")
print("  identical:", report["identical"], "| blocking:", report["blocking"], "| unverified:", report["unverified"])
for side in "ab":
    record = report["identities"][side]
    print(f"  side {side}: head {record['head'][:12]} | code from {record['learning_os_imported_from']} | cwd {record['cwd']}")
EOF
echo "size of the outputs kept: $(du -sh "$OUT" | cut -f1)"
