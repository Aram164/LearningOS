---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Research observations (OPERATOR)

Executable transcript of private research observation memory: capture an
evidence-grounded observation under the active `research-observer`
delegation without modifying Core canonical data or creating reading-card
debts, rediscover it via `research-search` without prior IDs, inspect it via
`research-inspect --verify-primary`, and run idempotent journal recovery.

## Capture, search, inspect, and recover observations

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world_research)" && export PY="$LOS_REPO/.venv/bin/python"
```

```scrut
$ "$PY" -c 'import datetime, json, os, pathlib; obs=json.loads(pathlib.Path(os.environ["LOS_OBSERVATIONS"]).read_text()); obs["now"]="2026-12-11T12:00:00+01:00"; pathlib.Path(os.environ["LOS_OBSERVATIONS"]).write_text(json.dumps(obs))' && echo ready
ready
```

```scrut
$ printf '%s' '{"workspace_id":"workspace-thesis-mle-medical","statement":"Fixture book defines source-demo-book baseline.","concepts":["concept-expected-value"],"limitations":"Synthetic single-page fixture check.","evidence":[{"source_id":"source-demo-book","material_relpath":"source-demo-book/book.pdf","evidence_type":"text-quote","page_start":1,"page_end":1,"exact_quote":"Fixture book for source-demo-book"}]}' > "$TMPDIR/research-draft.json" && los research-capture --draft "$TMPDIR/research-draft.json" --idempotency-key "proc-research-capture-001" --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d["status"]=="captured" and d["claim_support"]=="unchecked" and d["semantic_review"]=="unreviewed"; print(d["anchor_status"], d["replayed"])'
text-matched False
```

```scrut
$ OBS_ID=$(los research-search "source-demo-book" --workspace workspace-thesis-mle-medical --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d["status"]=="ok" and d["total_matched"]==1; print(d["hits"][0]["observation_id"])') && los research-inspect "$OBS_ID" --verify-primary --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin); assert d["canonical_status"]=="unpromoted" and d["primary_checks"][0]["ok"] is True; print(d["material_freshness"], d["occurrence_count"])'
current 1
```

```scrut
$ los research-recover --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], d["recovery_pending_after"])'
ok False
```
