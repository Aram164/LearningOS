---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Canonical claims (OPERATOR)

Executable transcript of working with canonical claims: read a note's claims
with their separate epistemic dimensions, check drafted claims before a note
writer pins them, and leave the scientific judgment to Aram. `claim-check`
writes nothing; `claim-review-record` is his reviewed gesture in the
LearningOS app and refuses every agent path.

## Check claims, draft claims, and leave the judgment to Aram

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world_claims)" && export PY="$LOS_REPO/.venv/bin/python"
```

A note's claims: token matching is reported apart from scientific support,
which stays `unchecked` until Aram reviews it.

```scrut
$ los claim-check --note note-claims-fixture --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin); s=d["claims"][0]["status"]; print(len(d["claims"]), s["anchor_verification"], s["scientific_support"], s["assessor_kind"])'
2 text-matched unchecked none
```

Draft mode verifies the evidence against the pinned page and returns the exact
claim blocks to put in the note body; nothing is written.

```scrut
$ printf '%s' '{"role":"synthesis","claims":[{"claim_id":"claim-draft-check","statement":"The fixture book names its source.","evidence":[{"source_id":"source-demo-book","material_relpath":"source-demo-book/book.pdf","evidence_type":"text-quote","page_start":1,"page_end":1,"exact_quote":"Fixture book for source-demo-book"}]}]}' > "$TMPDIR/claims-draft.json" && los claim-check --draft "$TMPDIR/claims-draft.json" --json | "$PY" -c 'import json,sys; d=json.load(sys.stdin)["draft"]; print(d["admissible"], len(d["canonical_claims"]), "los-claim" in d["rendered_markdown"])'
True 1 True
```

An agent cannot record a judgment: the direct command needs the app's
gateway envelope, and Core also refuses an operator-approved envelope
(`claim.review.record.channel-forbidden`).

```scrut
$ los claim-review-record --note note-claims-fixture --expected-note-revision 0 --claim claim-fixture-names-source --expected-claim-sha256 "sha256:05f7d8576e03f1ecf725b84bac1e06df4f7b87bb5a7dc96402dcf2d16a66fda1" --expected-evidence-digest 0207cf20d1c9079923f2b789890dc29201815bb1eb7f61d90297478248d59cb6 --expected-evidence-digest 61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6 --verdict supports --json > /dev/null 2>&1; echo "exit $?"
exit 2
```
