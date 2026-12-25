---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Capture routing (OPERATOR)

Executable transcript of the `log:` path: when the stage was explicitly
identified, the text is appended to the unit's working note with that stage
id through `unit.note.append`; otherwise it goes to the inbox through
`capture.create`. Neither capture moves the resume pointer or implies
progress. Each write is one call: `seal_envelope.py --submit` derives the
guards, seals the envelope and submits it, and its stderr line reports what
the commit's own validation proved, so no separate `validate.py` or
`warning_baseline.py` run follows. `tests/test_procedures.py` runs it with
Scrut; `<REPO>` comes from the `LOS_REPO` environment variable the test sets.

## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## A logged line for an identified stage is one unit-note append

```scrut {interpolated: true}
$ $H/los-seal --capability unit.note.append --payload '{"unit_id": "unit-demo-l01", "stage_id": ["stage-demo"], "text": "Log: the derivation finally clicked."}' --key log-stage-note-001 --request-id request-log-stage-note-001 --submit
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-log-stage-note-001","idempotency_key":"log-stage-note-001","capability":"unit.note.append","ok":true,"replayed":false,"transaction_id":"transaction-20261001-090000-001","receipt_path":"operations/transactions/transaction-20261001-090000-001.yaml","snapshot_after":"$LOS_FIXTURE_SNAPSHOT_2","result":{"ok":true,"unit_id":"unit-demo-l01","working_note":"curriculum/modules/module-demo/units/unit-demo-l01/notes.md","recorded_at":"2026-10-01T09:00:00+02:00","stage_ids":["stage-demo"],"attachments":[],"transaction_id":"transaction-20261001-090000-001","receipt_path":"operations/transactions/transaction-20261001-090000-001.yaml","artifact_revisions":{"unit-demo-l01":4},"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_2","replayed":false},"error":null}
```

## The newest receipt names the capability

```scrut
$ $H/los-assert-receipt --last --capability unit.note.append
```

## The line landed in the unit working note

```scrut
$ $H/los-assert-file curriculum/modules/module-demo/units/unit-demo-l01/notes.md --sha256 33b00c20201c1d7386ceefafcc1068efa8e05d2affa403df29e2e43a76e56b66
```

## A logged line with no stage is one inbox capture

```scrut {interpolated: true}
$ $H/los-seal --capability capture.create --payload '{"text": "Log: a stray thought with no stage yet."}' --key log-capture-001 --request-id request-log-capture-001 --submit
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-log-capture-001","idempotency_key":"log-capture-001","capability":"capture.create","ok":true,"replayed":false,"transaction_id":"transaction-20261001-090000-002","receipt_path":"operations/transactions/transaction-20261001-090000-002.yaml","snapshot_after":"$LOS_FIXTURE_SNAPSHOT_3","result":{"ok":true,"captured":"work/inbox/20261001-090000-log-a-stray-thought-with-no-stage-yet.md","transaction_id":"transaction-20261001-090000-002","receipt_path":"operations/transactions/transaction-20261001-090000-002.yaml","artifact_revisions":{"capture-request:log-capture-001":1},"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_3","replayed":false},"error":null}
```

## The newest receipt names the capability

```scrut
$ $H/los-assert-receipt --last --capability capture.create
```

## The drop landed in the inbox

```scrut
$ $H/los-assert-file work/inbox/20261001-090000-log-a-stray-thought-with-no-stage-yet.md --sha256 f2fdae6823a4d213b2faed613cffa09661caef3b46d8703ee894097e674de2a5
```

## The resume pointer did not move

```scrut
$ $H/los-assert-file curriculum/resume.yaml --sha256 1360307adc4f3cf81ae20860966e3e53d87eb779bfed8284ca970314c58fd858
```

## The study map shows no progress either

```scrut
$ $H/los-assert-file curriculum/modules/module-demo/units/unit-demo-l01/study-map.yaml --sha256 506b0fdd350e11960069e09ffd099e7ac616076a8b3425557614e9167bbfe141
```
