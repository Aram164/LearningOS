---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Record a module event (WORKFLOWS §10)

Executable transcript of settling one sitting: the bare attempt
command is refused, the sat attempt lands through its envelope, the
known withdrawal deadline lands on its sitting, the module status
stays enrolled while the grade is pending, and the module and
coordination views rebuild over the event. `tests/test_procedures.py`
runs it with Scrut; `<REPO>` comes from the `LOS_REPO` environment
variable the test sets.

## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## Capture the pre-refusal state

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st={"fp": canonical_fingerprint(Path(".")), "rc": sorted(glob.glob("operations/transactions/transaction-*.yaml"))}; json.dump(st, open(os.environ["TMPDIR"]+"/fp-refuse-bare.json", "w")); print("captured", len(st["rc"]))'
captured 1
```

## The bare attempt command is refused

```scrut {output_stream: stderr}
$ los module-attempt module-demo --termin 2 --date 2026-10-09 --result sat
los: INVALID_REQUEST: canonical writes must use GatewayEnvelopeV2; direct CLI application is disabled — apply it with `los capability module.attempt.record --payload-file ENVELOPE.json` (payload schema: `los capabilities module.attempt.record --json`; envelope: WORKFLOWS §25c)
[2]
```

## The refusal added no receipt and moved no canonical byte

```scrut
$ $LOS_REPO/.venv/bin/python -c 'import glob,json,os,sys; sys.path.insert(0, os.environ["LOS_REPO"]+"/tools"); from learning_os.store.fingerprint import canonical_fingerprint; from pathlib import Path; st=json.load(open(os.environ["TMPDIR"]+"/fp-refuse-bare.json")); fp=canonical_fingerprint(Path(".")); rc=sorted(glob.glob("operations/transactions/transaction-*.yaml")); assert fp==st["fp"], (fp, st["fp"]); assert rc==st["rc"], (rc, st["rc"]); print("unchanged")'
unchanged
```

## Seal the attempt with derived guards

1. append or update the attempt in the owning academic module's `module.yaml`
   through `module.attempt.record` (CLI `module-attempt`: `termin`, `date`,
   `result`, optional `grade` and `notes`) — never by hand edit;
2. record known available sitting dates/ranges, Rücktritt deadlines and
   Anmeldung windows as structured `examination.sittings`
   (with `withdrawal_deadline`) / `examination.registration_windows`
   facts in that same module; attempts still record what Aram actually chose;
   set a known withdrawal deadline on an existing sitting through
   `module.sitting.update` (CLI `module-sitting`, envelope recipe §25c);
3. update module `status` when warranted through `module.status.update`
   (CLI `module-status-update`, envelope recipe §25c);
4. rebuild module and coordination views.

```scrut {output_stream: stderr}
$ $H/los-seal --capability module.attempt.record --payload '{"module_id": "module-demo", "termin": 2, "date": "2026-10-09", "result": "sat"}' --key module-attempt-sat --request-id request-module-attempt-sat --guards auto --out "$TMPDIR/module-attempt-sat.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
seal_envelope: guards auto: module-demo=0
```

## Submit the attempt

```scrut {interpolated: true}
$ los capability module.attempt.record --payload-file "$TMPDIR/module-attempt-sat.json" > "$TMPDIR/module-attempt-sat.reply.json" && cat "$TMPDIR/module-attempt-sat.reply.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-module-attempt-sat","idempotency_key":"module-attempt-sat","capability":"module.attempt.record","ok":true,"replayed":false,"transaction_id":null,"receipt_path":null,"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","result":{"ok":true,"module_id":"module-demo","attempt":{"termin":2,"date":"2026-10-09","result":"sat"},"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","replayed":false,"private_only":true},"error":null}
```

## The private diary holds the attempt and the plan file stayed put

```scrut {interpolated: true}
$ $H/los-assert-private --reply "$TMPDIR/module-attempt-sat.reply.json" --snapshot "$LOS_FIXTURE_SNAPSHOT_1" --capability module.attempt.record
```

```scrut
$ $H/los-assert-file curriculum/modules/module-demo/module.yaml --sha256 4ae2ad31254f0d470993f4566c83a4f4056b20fc19c4317bd57c52b0ea809e19
```

## Reads show the sat attempt

```scrut
$ los inspect module-demo --json | $LOS_REPO/.venv/bin/python -c 'import json,sys; print([(a["termin"], a["result"]) for a in json.load(sys.stdin)["attempts"]])'
[(1, 'withdrawn'), (2, 'sat')]
```

## Seal the sitting deadline with derived guards

```scrut {output_stream: stderr}
$ $H/los-seal --capability module.sitting.update --payload '{"module_id": "module-demo", "termin": 2, "withdrawal_deadline": "2026-09-30"}' --key module-sitting-deadline --request-id request-module-sitting-deadline --guards auto --out "$TMPDIR/module-sitting-deadline.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
seal_envelope: guards auto: module-demo=0
```

## Submit the sitting deadline

```scrut {interpolated: true}
$ los capability module.sitting.update --payload-file "$TMPDIR/module-sitting-deadline.json" > "$TMPDIR/module-sitting-deadline.reply.json" && cat "$TMPDIR/module-sitting-deadline.reply.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-module-sitting-deadline","idempotency_key":"module-sitting-deadline","capability":"module.sitting.update","ok":true,"replayed":false,"transaction_id":null,"receipt_path":null,"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","result":{"ok":true,"module_id":"module-demo","termin":2,"withdrawal_deadline":"2026-09-30","snapshot_after":"$LOS_FIXTURE_SNAPSHOT_1","replayed":false,"private_only":true},"error":null}
```

## The private diary holds the deadline and the plan file stayed put

```scrut {interpolated: true}
$ $H/los-assert-private --reply "$TMPDIR/module-sitting-deadline.reply.json" --snapshot "$LOS_FIXTURE_SNAPSHOT_1" --capability module.sitting.update
```

```scrut
$ $H/los-assert-file curriculum/modules/module-demo/module.yaml --sha256 4ae2ad31254f0d470993f4566c83a4f4056b20fc19c4317bd57c52b0ea809e19
```

## Reads show the sitting deadline

```scrut
$ los inspect module-demo --json | $LOS_REPO/.venv/bin/python -c 'import json,sys; print([(s["termin"], s.get("withdrawal_deadline")) for s in json.load(sys.stdin)["examination"]["sittings"]])'
[(3, None), (2, '2026-09-30')]
```

## The status stays enrolled while the grade is pending

```scrut
$ grep "^status:" curriculum/modules/module-demo/module.yaml
status: enrolled
```

## Rebuild the module and coordination views

```scrut
$ los generate
published generated/manifest.json (atomic contract snapshot)
```

```scrut
$ $H/los-assert-file generated/module-view.md --exists
```

```scrut
$ $H/los-assert-file generated/coordination-view.md --exists
```

## Generated views stay plan-alone while reads carry the sat attempt

```scrut
$ grep -c "sat" generated/module-view.md
0
[1]
```

```scrut
$ los module-list | $LOS_REPO/.venv/bin/python -c 'import json,sys; print([(a["termin"], a["result"]) for m in json.load(sys.stdin) for a in m["attempts"]])'
[(1, 'withdrawn'), (2, 'sat')]
```
