---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Add a concept (WORKFLOWS §4)

Executable transcript of registering one concept: search both languages
for an existing equivalent, confirm the nearest neighbor is not one,
add the readable stable ID with its German alias and a short
disambiguation through `concept.create`, and rebuild the generated outputs.
Creating concepts in an initialized repository runs through `concept.create`
(`TransactionService`), emitting a receipt and bumping `registry-concepts`.
The what — labels, meanings and names — is in [FILING](../FILING.md)
section 4; this transcript is the how. `tests/test_procedures.py` runs this
transcript with Scrut; `<REPO>` comes from the `LOS_REPO` environment
variable the test sets.

## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## Search the English label

1. search labels and aliases (both languages);
2. reuse an existing concept if semantically equivalent;
3. create a readable stable ID; label in English; add German terms as aliases;
4. add only short disambiguation if necessary — never a full explanation;
5. rebuild generated outputs.

```scrut
$ los search "sample mean" --json
[]
```

```scrut {output_stream: stderr}
$ los search "sample mean" --json
los: no record matches all 2 terms; per-term record hits: sample=0 mean=1
```

## Search the German alias

```scrut
$ los search "Stichprobenmittel" --json
[]
```

```scrut {output_stream: stderr}
$ los search "Stichprobenmittel" --json
los: no record matches all 1 term; per-term record hits: stichprobenmittel=0
```

## The nearest neighbor is not equivalent

```scrut
$ los inspect concept-expected-value --json
{"aliases":["Erwartungswert"],"deprecated":false,"id":"concept-expected-value","path":"knowledge/concepts.yaml","title":"Expected value","type":"concept"}
```

A sample mean is not the population expectation, so no existing concept
is reused.

## Add the readable stable ID with a short disambiguation

```scrut
$ eval "$(los concept-create --record '{"concepts": [{"id": "concept-sample-mean", "label": "Sample mean", "aliases": ["Stichprobenmittel"], "description": "Mean of a finite sample; not the population expectation."}]}' --check | $H/los-bind CONCEPT_DIFF '$.diff_sha256')" && echo "$CONCEPT_DIFF"
sha256:e750135f7f8fd643f10086a0325c5e68a6dfcaf963582a99c7e0ff511a21e984
```

```scrut {output_stream: stderr}
$ $H/los-seal --capability concept.create --payload "{\"record\": {\"concepts\": [{\"id\": \"concept-sample-mean\", \"label\": \"Sample mean\", \"aliases\": [\"Stichprobenmittel\"], \"description\": \"Mean of a finite sample; not the population expectation.\"}]}, \"expected_diff_sha256\": \"$CONCEPT_DIFF\"}" --key s04-concept --request-id request-s04-concept --guards auto --out "$TMPDIR/s04-concept.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
seal_envelope: guards auto: registry-concepts=0
```

`--guards auto` seals a new request against the registry as it is at
sealing time: it does not carry the preview's snapshot or
`registry-concepts` revision forward. What does carry forward is
`expected_diff_sha256`, which binds the exact records and their destination
file, and apply re-checks every id, label and alias collision. To hold the
guards of the preview you reviewed, seal from its check record instead
(`--check-out` on the check, then `--guards-from`); that envelope is refused
as a concurrency conflict once anything else has committed.

```scrut {interpolated: true}
$ los capability concept.create --payload-file "$TMPDIR/s04-concept.json"
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":2,"request_id":"request-s04-concept","idempotency_key":"s04-concept","capability":"concept.create","ok":true,"replayed":false,"transaction_id":"transaction-20261001-090000-001","receipt_path":"operations/transactions/transaction-20261001-090000-001.yaml","snapshot_after":"$LOS_FIXTURE_SNAPSHOT_2","result":{"ok":true,"created":["concept-sample-mean"],"transaction_id":"transaction-20261001-090000-001","receipt_path":"operations/transactions/transaction-20261001-090000-001.yaml","artifact_revisions":{"registry-concepts":1},"snapshot_after":"$LOS_FIXTURE_SNAPSHOT_2","replayed":false},"error":null}
```

```scrut
$ $H/los-assert-receipt --last --capability concept.create
```

## The addition validates clean

```scrut
$ (set -o pipefail; los validate | tail -n 1)
0 error(s), 12 warning(s) — OK
```

## Rebuild the generated outputs

```scrut
$ los generate
published generated/manifest.json (atomic contract snapshot)
```

## The index carries the new concept

```scrut
$ grep -n "Sample mean" generated/concept-index.md
10:**S:** [Sample mean](#sample-mean)
33:## Sample mean
```

## The registry resolves the new ID

```scrut
$ los inspect concept-sample-mean --json
{"aliases":["Stichprobenmittel"],"deprecated":false,"description":"Mean of a finite sample; not the population expectation.","id":"concept-sample-mean","path":"knowledge/concepts.yaml","title":"Sample mean","type":"concept"}
```
