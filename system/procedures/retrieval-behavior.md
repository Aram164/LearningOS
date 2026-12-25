---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Retrieval behavior (CLAUDE §7)

Executable transcript of answering through the task-shaped reads:
resolve a concept through its alias, inspect it, relate it, read
what explains it, open the note bodies, read the source's
evaluations, find exam artifacts by role and concept, show the
trails behind worked-through questions, answer exam questions from
the owning module, and orient operational questions from the brief
and coordination. All reads; none writes a canonical record. The
fixture ships without the generated fallbacks (domain atlas,
`FILES.txt`, health report), so those conditional branches stay
unpinned. The first read finds no current projection and publishes
it as generation would, so the generated views exist after it.
`tests/test_procedures.py` runs it with Scrut; `<REPO>` comes from
the `LOS_REPO` environment variable the test sets.

## Shared operating rules


Retrieve through OPERATOR's task-shaped reads — `inspect`, `related`,
`search`, `material-context`, `note-read`, and `bootstrap --brief` — never by
opening generated views first. The generated views
(`generated/concept-index.md`, `generated/domain-atlas.md`,
`generated/coordination-view.md`) are the human or bulk fallback: open one
only when the targeted reads are insufficient.

When asked about a **concept**:

1. resolve the id with `search` (aliases, including German ones, match as values);
2. read it with `inspect CONCEPT_ID`, then `related CONCEPT_ID` for the units
   whose stages tag it and for prerequisites and related concepts (each edge
   reasoned in `via`);
3. read what explains it with `material-context --concept CONCEPT_ID` — notes
   join by their own tags or as route-direct evidence, never through a shared
   source alone — then open the note bodies with `note-read`;
4. read contextual source evaluations with `inspect SOURCE_ID`;
5. include active workspace context only when relevant;
6. exclude archived workspaces unless history is requested.

When asked for **exam artifacts** ("mock exams for AML"): search notes by
`role` + concept (`search --type note`).

When asked **"have I actually worked through this?"**: read the relevant notes
with `note-read` and answer with the evidence attached to them (derivations,
exercises, implementations) — or its documented absence. Never declare mastery;
show trails.

When asked about **exams, registrations, or grades**: answer from the owning
partitioned academic module (`inspect MODULE_ID` carries its attempts and
sittings) — never from frozen snapshots or prose copies.

When a topic **explodes into prerequisites** (scope explosion): propose a triage — *required now / helpful now / defer / reference only* — sized to the workspace objective, record accepted deferrals in the workspace `Deferred` section, and recommend the smallest useful next source or prerequisite. Preserve the wider graph in concept relations without forcing it into the current scope.

When asked "what should I do next" or about **operational state**: start with
`bootstrap --brief`, then the named workspace plus `inspect`; use `inspect
coordination` when priorities matter. Recommendations are computed fresh, not
read from stored plans.

**Cross-domain reach (ADR-005).** When asked where or how to learn something, for source recommendations, or when no concept alias matches the query: search and relate across ALL domains — not just the active workspace's — before concluding the repository has nothing, orienting with the `domain_atlas` glance on `bootstrap --brief`. Name relevant shelves and crosswalks from other domains whenever they exist; a question standing in one module may be answered by another domain's shelf. Open the full generated domain atlas only when the targeted reads are insufficient. If the atlas has no hit either, `materials/FILES.txt` (rebuilt by `make materials`) lists every unregistered file by name — offer a grep there before answering "we don't have this". Visibility debt (sources no concept, shelf, or note points to) is reported in `generated/reports/health.md`; it is repaid on use (WORKFLOWS §6a), never as a bulk project.

Never rely solely on folder names.

---


## Build the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```

## The fixture ships without the generated fallbacks

```scrut
$ $H/los-assert-file generated/domain-atlas.md --absent
```

```scrut
$ test ! -e "$(dirname "$LOS_FX")/materials/FILES.txt" && echo "FILES.txt absent"
FILES.txt absent
```

```scrut
$ $H/los-assert-file generated/reports/health.md --absent
```

## Resolve the concept through its alias

```scrut
$ los search Erwartungswert
[{"id":"concept-expected-value","type":"concept","title":"Expected value","path":"knowledge/concepts.yaml","status":null,"state":null,"deprecated":false,"semantic_review":null,"authorship":null}]
```

## Read the concept

```scrut
$ los inspect concept-expected-value
{"aliases":["Erwartungswert"],"deprecated":false,"id":"concept-expected-value","path":"knowledge/concepts.yaml","title":"Expected value","type":"concept"}
```

## Relate it with reasoned edges

```scrut {interpolated: true}
$ los related concept-expected-value
> los_snapshot_status=$?; eval "$(los_fixture_values)"; (exit "$los_snapshot_status")
{"schema_version":1,"snapshot_id":"$LOS_FIXTURE_SNAPSHOT_1","contract":"related-records","id":"concept-expected-value","items":[{"id":"concept-variance","type":"concept","title":"Variance","path":"knowledge/concepts.yaml","via":["relation"]},{"id":"note-demo","type":"note","title":"Demo note","path":"knowledge/notes/mathematics/note-demo.md","via":["backlink:concept_to_notes"]},{"id":"note-demo-analysis","type":"note","title":"Expected value — analysis of Demo Book §1","path":"knowledge/notes/mathematics/note-demo-analysis.md","via":["backlink:concept_to_notes"]},{"id":"unit-demo-l01","type":"unit","title":"Expected value","path":"curriculum/modules/module-demo/units/unit-demo-l01/unit.yaml","via":["stage-concept:stage-demo-pending"]}],"total":4,"offset":0,"next_offset":null,"retention":{"about":"concept-expected-value","lane_limits":{"compare":2,"bridge":2,"evidence":1},"compare":[{"id":"note-demo-analysis","type":"note","title":"Expected value — analysis of Demo Book §1","shows":"","needs":"","leaves_out":"","authorship":null,"role":"reference","concepts":["concept-expected-value"],"section":"Expected value — analysis of Demo Book §1","excerpt":"The derivation weights every outcome by its probability.","lane":"compare","reason":"same topic: Expected value; shares terms: analysis, book, demo, expected; same source source-demo-book/book.pdf pages 1","via":["topic:concept-expected-value","term:analysis","term:book","term:demo","term:expected","material"],"material":{"material":"source-demo-book/book.pdf","recorded_source_digest":"61b4d4e33f928a4f6801ae74b3e940e0cfac1285aa4a958d46ce0ae142b49ed6","inspected_range":{"start":1,"end":1}}},{"id":"note-demo","type":"note","title":"Demo note","shows":"","needs":"","leaves_out":"","authorship":null,"role":"synthesis","concepts":["concept-expected-value"],"section":"","excerpt":"Body prose.","lane":"compare","reason":"same topic: Expected value; shares terms: demo, note","via":["topic:concept-expected-value","term:demo","term:note"]}],"bridge":[],"evidence":[],"searched":{"notes":2,"topics":1,"neighbours":1},"empty_reason":null}}
```

## Read what explains it

```scrut
$ los material-context --concept concept-expected-value | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["total"]); [print(i["origin"], i["id"], i["title"]) for i in d["items"]]; print(d["items"][0]["source"]["ref"], d["items"][0]["source"]["pages"], d["items"][0]["source"]["freshness"])'
material-context 1
analysis-note note-demo-analysis Expected value — analysis of Demo Book §1
source-demo-book/book.pdf [1, 1] current
```

## Find the page inside a wide route

On a whole-book or long-chapter route, do not read the route end to end or
settle for a cut-off `material-span --extract` excerpt. Locate the page first
with `material-search --unit UNIT_ID "terms"` (PDF text only; video
transcripts, notebooks and scans are not searched), then read the hit's
`span_reference` pages with `material-span` (or `material-study-span` in a
study session; inside `tools/study_launch.py`, the broker rewrites
`material-span ... --extract` to `material-study-span` and injects
`--session`). In study mode, inspect inline reading cards (`hits[].cards` and
`study` on `material-search`; `study_cards` on `material-context`) before
opening PDFs, read narrow `span_reference` ranges, settle every open `rd-...`
entry with `material-card-settle ENTRY --card JSON` or
`--dismiss irrelevant --reason REASON`, and pass `--omit-covered-text` when
re-checking covered spans.

### Search one paper or one source

When the request names a paper, a report or a research source rather than a
course, scope the search instead of hoping the ranking favors it:

- `--material RELPATH` searches exactly one PDF. `RELPATH` is the same
  materials-root-relative path `material-span --material` accepts, and the
  paths a search hit names are already in that spelling.
- `--source SOURCE_ID` searches the local material one registered source
  declares — its single file, or every PDF under its folder — with or without
  curriculum routes. It never widens to files the source does not name.
- Both compose with each other and with `--unit`/`--module`: every supplied
  scope narrows the candidate set before ranking, and a valid but empty
  intersection answers with zero hits instead of an unrestricted search.

A scoped answer gains one `scope` object: `state` is `indexed`, `partial`,
`not-indexed`, `unavailable` or `empty-intersection`; `unindexed` lists the
requested PDFs the index cannot search with a reason each (`not-in-text-cache`,
`no-text`, `changed-since-index`, `missing-local-file`, `outside-filter`,
`cache-entry-invalid`, `legacy — run --refresh`); `unavailable_reason` names
why a registered source has nothing local (`no-local-material`,
`material-unresolved`, `material-missing`, `no-searchable-material`). Read
`coverage.scope_complete` as a statement about the requested scope only, not
about the corpus. An unindexed scope is a build problem, not a missing fact:
rebuild the text cache and index the way the section above does before
concluding the paper says nothing.

### Read a paper without navigation overhead

`--compact` returns the same answer as `material-search-compact-v1`: identical
ordered hits, material paths and physical pages, without curriculum bindings,
route references, matched-page lists or block annotations. Use it when the
question is what a paper says rather than where a unit sits: it keeps the
snippet, `span_pages`, `material_reference`, `coverage`, `scope`, `freshness`,
the semantic disclosure and `observations_sha256`, so continuation and
evidence reads are unchanged. Study cards and the `study` summary a session
attached are never dropped.

A hit's `bibliographic` object carries the registered identity of the exact PDF
verified for its digest, including the copy in `material_reference` when the
indexed path is stale. `title`, `authors`, `year` and `organization` are filled
from the registry when exactly one source's `material` names that file.
`material_binding` says `exact-file`,
`folder` or `multiple-sources`; a folder source never lends its title to one
file inside it, and registered metadata is not independently verified
publication data. Cite the identity, but read the page for the claim.

Use `material-span --compact` for the `material-span-compact-v1` evidence-reading
projection. It includes the materials-relative path, pinned digest, text and
delivery fields for each span. The default `material-span-v1` also includes
analysis references and navigation metadata. In a study read, `--compact` gives
`material-study-span-compact-v1` after reading-memory gating and settlement
checks, with the full `study` block and cards. With `--omit-covered-text`, a
covered span retains its page selection and sets `excerpt_omitted: covered`,
empty excerpt delivery lists and `excerpt_complete: false`.

For either span form, `pages` lists the physical PDF pages selected.
`pages_delivered` lists full page chunks in the flattened `excerpt`,
`pages_partially_delivered` identifies a page whose text was cut, and
`pages_unreadable` names the selected pages with no extractable text.
`excerpt_complete` says whether the excerpt delivered every readable selected
page. For an explicit `--pages` or a route locator with page ranges,
`requested_pages`, `pages_outside_file` and `pages_unselected` show how that
selection relates to the request. A request wholly beyond the file reports
`extraction: unreadable` with the same request fields and the known page
count. Check `next_action` when a page was cut or fell outside the file or
page limit.

Use `--layout` with the direct `material-span --material` form outside the
study profile. Layout text is attributed to the selected physical pages
and has its own `layout_pages_delivered`, `layout_pages_partially_delivered`
and `layout_pages_unreadable` lists. The layout extractor can still return
attributed text for a valid selection when the flattened excerpt is
unreadable. A timeout or unattributable extraction sets
`layout_extraction: unavailable`. The study profile rewrites extraction
requests to `material-study-span`, whose request supports the flattened
excerpt only.

### Example: study request over a lecture PDF with reading-memory settlement and reuse

Learner request: *"In `unit-demo-l01`, where does the lecture present the Chebyshev deviation bound, and what is on the next page before the worked example?"*

Build the fixture's disposable text cache and FTS5 index, then search the unit's PDF materials and reading memory:

```scrut
$ export S=11111111-1111-4111-8111-111111111111 R=route-b2f1f80014860a929a3af0bc PY=$LOS_REPO/.venv/bin/python && $PY $LOS_REPO/tools/material_text.py --cache-dir "$LOS_FX/generated/.text-cache" --manifest "$LOS_FX/records/materials-manifest.yaml" --materials-root "$(dirname "$LOS_FX")/materials" > /dev/null && $PY $LOS_REPO/tools/build_material_search_index.py --root "$LOS_FX" > /dev/null
```

```scrut
$ los material-search --unit unit-demo-l01 "Chebyshev" --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); h = d["hits"][0]; print(d["contract"], d["status"], d["study"]["cards"]); print(h["material"], h["page"], h["span_reference"]["pages"], h["cards"])'
material-search-v1 ok 0
source-demo-book/lecture-01.pdf 19 pdf p. 19 []
```

No card covers page 19 yet (`cards: []`). Read the narrow `span_reference` range (`pdf p. 19`) on route `route-b2f1f80014860a929a3af0bc`, which returns the excerpt and opens reading entry `rd-b791b4e8f829196f`:

```scrut
$ los material-study-span unit-demo-l01 "$R" --extract --pages "pdf p. 19" --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); r = d["study"]["reads"][0]; print(d["contract"], r["state"], r["entry"], r["pages"]); print(d["span"]["spans"][0]["excerpt"].strip()); print([e["entry"] for e in d["study"]["open_entries"]])'
material-study-span-v1 opened rd-b791b4e8f829196f pdf p. 19
--- PDF p.19 ---
Expected value, page 19 of 24: Chebyshev squares the deviation bound
['rd-b791b4e8f829196f']
```

Settle `rd-b791b4e8f829196f` with `material-card-settle --card` (`paraphrase` 20–800 chars, matched `kinds` and `pointers[].kind`, `page` inside the entry's range):

```scrut
$ los material-card-settle rd-b791b4e8f829196f --card '{"paraphrase": "Chebyshev bounds tail deviations by squaring the distance from the mean.", "kinds": ["statement"], "pointers": [{"page": 19, "kind": "statement", "label": "Chebyshev squared-deviation bound"}], "concepts": ["concept-expected-value"]}' --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["outcome"], d["card"]["card"], d["card"]["pages"], d["remaining"])'
material-card-settle-v1 saved card-395ded80ff4a721e-p19-19 pdf p. 19 []
```

Read `pdf p. 20` (a transition line before the worked example, opening `rd-c255e393ce320d62`) and settle it with a legitimate `--dismiss irrelevant --reason`:

```scrut
$ los material-study-span unit-demo-l01 "$R" --extract --pages "pdf p. 20" --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); r = d["study"]["reads"][0]; print(r["state"], r["entry"], d["span"]["spans"][0]["excerpt"].splitlines()[-1])'
opened rd-c255e393ce320d62 Expected value, page 20 of 24: the first pass ends here, example unread
```

```scrut
$ los material-card-settle rd-c255e393ce320d62 --dismiss irrelevant --reason "Section break page noting that the first pass ends before the worked example." --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["outcome"], d["entries"][0]["state"], d["card"], d["remaining"])'
material-card-settle-v1 dismissed-irrelevant settled None []
```

On a repeat lookup, `material-search` returns the saved card inline on `hits[].cards`, and `material-study-span ... --omit-covered-text` reuses it (`state: "covered"`, `excerpt_omitted: "covered"`, `open_entries: []`):

```scrut
$ los material-search --unit unit-demo-l01 "Chebyshev" --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); c = d["hits"][0]["cards"][0]; print(d["study"]["cards"], c["card"], c["kinds"], c["paraphrase"])'
1 card-395ded80ff4a721e-p19-19 ['statement'] Chebyshev bounds tail deviations by squaring the distance from the mean.
```

```scrut
$ los material-study-span unit-demo-l01 "$R" --extract --omit-covered-text --pages "pdf p. 19" --session "$S" | $PY -c 'import json,sys; d = json.load(sys.stdin); r = d["study"]["reads"][0]; s = d["span"]["spans"][0]; print(r["state"], r["covered_by"], s["excerpt_omitted"], d["study"]["memory"][0]["card"], d["study"]["open_entries"])'
covered ['card-395ded80ff4a721e-p19-19'] covered card-395ded80ff4a721e-p19-19 []
```

The learner's own notes are searched separately, over their full bodies:

```scrut
$ los search --type note --content "expected value" | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"], d["total"]); [print(i["id"], i["path"]) for i in d["items"]]'
note-content-search 2
note-demo knowledge/notes/mathematics/note-demo.md
note-demo-analysis knowledge/notes/mathematics/note-demo-analysis.md
```

## Open the explaining note body

```scrut
$ los note-read note-demo-analysis | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["note_id"], d["path"], d["content_sha256"], d["total_characters"])'
note-demo-analysis knowledge/notes/mathematics/note-demo-analysis.md sha256:ecd673fe86ebb2952d5efaf15ee8c4dc49f2f10c3710b795f3b8b0cafd23330c 750
```

## Read the source's contextual evaluations

```scrut
$ los inspect source-demo-book | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["id"], d["title"], d["source_type"]); print(d["material"], d["material_exists"]); [print(e["level"], e["roles"], e["concepts"]) for e in d["evaluations"]]'
source-demo-book Demo Book book
material://source-demo-book/book.pdf True
introductory ['first-learning'] ['concept-expected-value']
```

## Find exam artifacts by role and concept

```scrut
$ los search --type note "reference expected-value"
[{"id":"note-demo-analysis","type":"note","title":"Expected value — analysis of Demo Book §1","path":"knowledge/notes/mathematics/note-demo-analysis.md","status":null,"state":null,"deprecated":null,"semantic_review":null,"authorship":null}]
```

## Show the trails behind worked-through questions

```scrut
$ los inspect note-demo | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["id"], d["role"]); print(d["evidence"]); print(d["concepts"], d["sources"])'
note-demo synthesis
[]
['concept-expected-value'] ['source-demo-book']
```

## Answer exam questions from the owning module

```scrut
$ los inspect module-demo | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["id"], d["title"], d["semester"]); [print(a["termin"], a["date"], a["result"]) for a in d["attempts"]]; [print(s["termin"], s["date"], s["label"]) for s in d["examination"]["sittings"]]'
module-demo Demo Module sose-2026
1 2026-07-27 withdrawn
2 2026-10-09 registered
3 2000-01-01 Elapsed sitting with no attempt
2 2026-10-09 2. Termin
```

## Orient operational questions from the brief

```scrut
$ los bootstrap --brief | $LOS_REPO/.venv/bin/python -c 'import json,sys; d = json.load(sys.stdin); print(d["contract"]); print(d["pointer_state"], d["resume_pointer"]["unit_id"]); print(d["counts"]["inbox_items"], d["owed_study_maps"])'
bootstrap-brief
confirmed unit-demo-l01
3 ['unit-demo-l02']
```

## Read coordination when priorities matter

```scrut
$ los inspect coordination
{"id":"coordination","path":"work/COORDINATION.md","sections":{"Commitments":"(none)","Deferrals":"- Demo module deferred to 2. Termin (date lives in records/modules.yaml)","Dependencies":"(none)","Priorities":"(none)"},"type":"coordination","content_sha256":"sha256:667bbd75392b1acdc610aa249aa5f2fe3d7659603901f415b36eda30fe2b4655","section_sha256":{"Commitments":"sha256:552e423045fcbd949252397b4bee754f0b8f99b1bbbe41edc9b25dbfc81b146a","Deferrals":"sha256:c7fd808ba806ad0f53559df2a76f3f3afb32b3cd79e3227ed0d6133abdc962b2","Dependencies":"sha256:552e423045fcbd949252397b4bee754f0b8f99b1bbbe41edc9b25dbfc81b146a","Priorities":"sha256:552e423045fcbd949252397b4bee754f0b8f99b1bbbe41edc9b25dbfc81b146a"}}
```

## Reads write no canonical record

The first read published the missing projection, so the views exist
now. That clears the fixture's one `HYGIENE-VIEWS` warning (views
absent) and changes nothing else.

```scrut
$ $H/los-assert-file generated/domain-atlas.md --exists
```

```scrut
$ los validate | tail -n 1
0 error(s), 12 warning(s) — OK
```
