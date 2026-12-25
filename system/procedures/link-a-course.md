---
defaults:
  environment:
    TZ: Europe/Berlin
---

# Link a course

How to link a new course after Step 2. Start the course with [start-a-module.md](start-a-module.md) and each lecture with [process-a-lecture.md](process-a-lecture.md). Write canonical records only through `los` and the gateway; never through a second store or a plan table.

1. **Start and process.** Create the module, workspace, units and decks as those procedures say. Each lecture unit has a knowledge map of lecture points; every point gets the topics a student could answer questions about after these slides alone (at most three), or the empty list after looking if nothing fits. Use `los unit-plan-revise UNIT --file F --check --report-out R.json`, then `--apply-reviewed-sha256 sha256:<of F> --review-report R.json`; F carries only `concept_ids` changes.
2. **Topics.** Before linking, read the topic list for the course. New topics use the forms in [FILING](../FILING.md) §4 and §7: label, first German name, other names, main area first, one plain-sentence meaning. Use `concept-create --file` for a new topic and `concept-topics-revise --file` for areas/names/meaning; free a name another topic holds first. An explanation of an old idea in a new course becomes a further explanation of the same topic; never copy a topic.
3. **Connections.** Lecture by lecture, add only real connections using the kinds in [FILING](../FILING.md) §6: `requires` only when A's statement contains a word, symbol or step meaning B (curating only; no cycle); otherwise one loose kind (`applies-in`, `motivates`, `contrasts-with`, `generalizes`, `derives`) by what most of the relation does. Every new connection carries file, page and a quote of the words on that page (at most 12); keep that evidence and remember that it proves the place, not the claim. Use `concept-relations-change`; never invent a link from a similar name.
4. **Count.** Run `.venv/bin/python tools/link_coverage.py COURSE` (COURSE may be the module id, title, or a short label such as M2, AML, Algo 2). It prints how many lecture points are looked at and how many places cover a linked point, name a topic, or are not reached. In the app the course page shows `Topics: X of Y lecture points` while any point is still unlooked; when that line disappears the course is complete. Also confirm counts against the baseline when migrating an existing course.
5. **Second reading.** Run `.venv/bin/python tools/link_coverage.py COURSE --sample SEED > sheet.md` and give the sheet and the changed records to a model of another company in a chat of its own: it must read every new/changed `requires` and every program-suggested connection (any kind, page opened), plus the drawn sample of 60 lecture-point links (at most 1 wrong) and 20 meanings (at most 1 wrong). A failed sample means re-read and correct the whole relevant table, then draw a new seed; never sample until one passes. The second reading is an independent quality gate, never replaced by the builder's own check.
6. **Partner suggestions.** For a curating session, `.venv/bin/python tools/link_coverage.py [COURSE] --partners` reads Core records and the existing material search index, lists the 100 best pairs of topics that share book pages, words or neighbouring lectures (best first, with book count), and leaves out every pair already connected, vetoed or retracted. Suggestions are never stored automatically: open the page, choose a kind by FILING §6, and store only with the page and its words.

`--questions` prints question-log curation signals once Step 4 records them; it never prints his words.

## Executable check on the fixture

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)" && export H=$LOS_REPO/tests/procedure_helpers
```
```scrut
$ $LOS_REPO/.venv/bin/python -B $LOS_REPO/tools/link_coverage.py --root "$LOS_FX" module-demo
module-demo: 2 of 3 lecture points looked at · 2 places: 2 cover a linked point, 0 name a topic, 0 not reached {}
```
```scrut
$ $LOS_REPO/.venv/bin/python -B $LOS_REPO/tools/link_coverage.py --root "$LOS_FX" module-demo --sample 1 | head -1
# Second reading · module-demo · seed 1
```
