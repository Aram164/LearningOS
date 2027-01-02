---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Update coordination (WORKFLOWS §9)

Executable transcript of revising one coordination section: read the
current digest, review the check diff, and apply the reviewed text
with the previous content hash through the envelope. A stale digest
is refused. Exam dates, workspace statuses, and workspace lists stay
out of the revised bytes; the attempt half of a stated operational
fact belongs to the module-event transcript. `tests/test_procedures.py`
runs it with Scrut; `<REPO>` comes from the `LOS_REPO` environment
variable the test sets.

## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## Read the current content digest

1. prepare the replacement text for one existing section of
   `work/COORDINATION.md` — facts only, stated plainly — and review the
   `coordination-section-revise --check` before/after diff (`--check`
   needs no digest; it prints the diff with the current one);
2. never copy exam dates, workspace statuses, or workspace lists into it;
3. apply through `coordination.section.revise` with the reviewed text inline,
   the previous file SHA-256 from `inspect coordination`
   (`content_sha256`), snapshot and coordination revision. Personal
   coordination sections are kept in his private diary (ADR-038), so
   `work/COORDINATION.md` and the canonical snapshot stay unchanged while
   authenticated reads lay the revised section over the plan.

```scrut
$ eval "$(los inspect coordination --json | $H/los-bind COORD_SHA '$.content_sha256')" && echo "$COORD_SHA"
sha256:667bbd75392b1acdc610aa249aa5f2fe3d7659603901f415b36eda30fe2b4655
```

## Review the check diff without a digest

```scrut {interpolated: true}
$ los coordination-section-revise Commitments --text "Ship the demo module plan." --check
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"ok":true,"section":"Commitments","before":"(none)","after":"Ship the demo module plan.","expected_content_sha256":"sha256:667bbd75392b1acdc610aa249aa5f2fe3d7659603901f415b36eda30fe2b4655","expected_snapshot":"$LOS_FIXTURE_SNAPSHOT_1","expected_revisions":{"coordination":0},"write_paths":[],"private_only":true}
```

## Capture the pre-refusal state

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st={"fp": canonical_fingerprint(Path(".")), "rc": sorted(glob.glob("operations/transactions/transaction-*.yaml"))}; json.dump(st, open(os.environ["TMPDIR"]+"/fp-refuse-stale.json", "w")); print("captured", len(st["rc"]))'
captured 1
```

## A stale digest is refused

```scrut {output_stream: stderr}
$ $H/los-seal --capability coordination.section.revise --payload '{"section": "Commitments", "text": "Ship the demo module plan.", "expected_content_sha256": "sha256:0000000000000000000000000000000000000000000000000000000000000000"}' --key coord-stale --request-id request-coord-stale --guards auto --out "$TMPDIR/coord-stale.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
seal_envelope: placeholder content digest sha256:0000000000000000000000000000000000000000000000000000000000000000; the current content digest is sha256:667bbd75392b1acdc610aa249aa5f2fe3d7659603901f415b36eda30fe2b4655 (read it with `inspect coordination`); fix the payload and seal again
[2]
```

## The refusal added no receipt and moved no canonical byte

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st=json.load(open(os.environ["TMPDIR"]+"/fp-refuse-stale.json")); fp=canonical_fingerprint(Path(".")); rc=sorted(glob.glob("operations/transactions/transaction-*.yaml")); assert fp==st["fp"], (fp, st["fp"]); assert rc==st["rc"], (rc, st["rc"]); print("unchanged")'
unchanged
```

## Seal the revision with derived guards

```scrut {output_stream: stderr}
$ $H/los-seal --capability coordination.section.revise --payload "{\"section\": \"Commitments\", \"text\": \"Ship the demo module plan.\", \"expected_content_sha256\": \"$COORD_SHA\"}" --key coord-commit --guards auto --check-out "$TMPDIR/coord-commit-check.json" > /dev/null
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
seal_envelope: guards auto: coordination=0
```

Inspect the saved check report before approving the revision. Seal the approved draft with the report's guards.

```scrut
$ $H/los-seal --guards-from "$TMPDIR/coord-commit-check.json" --request-id request-coord-commit --out "$TMPDIR/coord-commit.json"
```

## Submit the revision

```scrut {interpolated: true}
$ los capability coordination.section.revise --payload-file "$TMPDIR/coord-commit.json" > "$TMPDIR/coord-commit.reply.json" && cat "$TMPDIR/coord-commit.reply.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-coord-commit","idempotency_key":"coord-commit","capability":"coordination.section.revise","ok":true,"replayed":false,"transaction_id":null,"receipt_path":null,"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","result":{"ok":true,"section":"Commitments","snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","replayed":false,"private_only":true},"error":null}
```

## The private diary holds the revision and the plan file stayed put

```scrut {interpolated: true}
$ $H/los-assert-private --reply "$TMPDIR/coord-commit.reply.json" --snapshot "$LOS_FIXTURE_SNAPSHOT_1" --capability coordination.section.revise
```

```scrut
$ $H/los-assert-file work/COORDINATION.md --sha256 667bbd75392b1acdc610aa249aa5f2fe3d7659603901f415b36eda30fe2b4655
```

## Reads show the reviewed section

```scrut
$ los inspect coordination --json | $LOS_REPO/.venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["sections"]["Commitments"])'
Ship the demo module plan.
```
