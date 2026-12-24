# Change one fact

Eight ordinary changes. [FILING](../FILING.md).

Look `tools/seal_envelope.py --capability CAP --payload @p.json --key KEY --guards auto --check-out rec`; submit `tools/seal_envelope.py --guards-from rec --submit`.

| Says | Fact | Op | Payload |
|---|---|---|---|
| Rename a topic | `knowledge/concepts.yaml` | concept.topics.revise | {records:[{id,label}]} |
| Undo it | same | concept.topics.revise | {records:[{id,label:old,remove_names:[new]}]} |
| Another main area | same | concept.topics.revise | {records:[{id,primary:TOPIC,add:[TOPIC]}]} |
| Add must know first | `knowledge/concept-relations.yaml` | concept.relations.change | {change:{operations:[{action:add,new:requires row}]}} |
| Withdraw a connection | same | concept.relations.change | {change:{operations:[{action:replace,old:ROW,new:ROW+retracted}]}} |
| File an explanation | `knowledge/notes/…` | note.create | {note,body_file,body_file_sha256} |
| Correct the page of a place | `curriculum/modules/*/source-map.yaml` | route.patch | {unit_id,route_id,changes,claim_evidence} |
| Add a video or chapter | same | unit.plan.revise | {unit_id,record:{plan_contract,route_changes,claim_evidence}} |

```scrut
$ eval "$($LOS_REPO/tests/procedure_helpers/los-fixture rich_world)"; export H=$LOS_REPO/tests/procedure_helpers F=sources/topics.yaml; L=los; a() { $H/los-seal --capability "$1" --payload "$2" --key "$3" --guards auto --check-out "$TMPDIR/$3" >/dev/null && $H/los-seal --guards-from "$TMPDIR/$3" --submit >/dev/null && echo ok; }; t() { eval "$($L concept-topics-revise --record "$1" --check | $H/los-bind D '$.diff_sha256')"; a concept.topics.revise "{\"record\":$1,\"expected_diff_sha256\":\"$D\"}" "$2"; }; printf 'thematic_groups:\n- {id: thematic-group-a, title: A, order: 1}\n' > curriculum/thematic-groups.yaml; printf 'topics:\n- {id: topic-a, title: A, domain: thematic-group-a}\n' > $F; printf '\n- id: source-v\n  title: V\n  type: video\n' >> sources/sources.yaml; echo ready
ready
```
```scrut
$ t '{"records":[{"id":"concept-variance","label":"Streuung"}]}' k1
ok
```
```scrut
$ t '{"records":[{"id":"concept-variance","label":"Variance","remove_names":["Streuung"]}]}' k2
ok
```
```scrut
$ t '{"records":[{"id":"concept-variance","primary":"topic-a","add":["topic-a"]}]}' k3
ok
```
```scrut
$ a concept.relations.change '{"change":{"operations":[{"action":"add","new":{"from":"concept-variance","type":"requires","to":"concept-expected-value","context":"x","source":"note-demo","origin":"pilot"}}]}}' k4
ok
```
```scrut
$ a concept.relations.change '{"change":{"operations":[{"action":"replace","old":{"from":"concept-variance","to":"concept-expected-value","type":"builds-on"},"new":{"from":"concept-variance","to":"concept-expected-value","type":"builds-on","status":"retracted","status_reason":"x"}}]}}' k5
ok
```
```scrut
$ a note.create "{\"note\":{\"id\":\"note-one\",\"title\":\"T\",\"path\":\"knowledge/notes/mathematics/note-one.md\"},\"body_file\":\"$F\",\"body_file_sha256\":\"sha256:$(sha256sum $F|cut -c-64)\"}" k6
ok
```
```scrut
$ a route.patch '{"unit_id":"unit-demo-l01","route_id":"route-b2f1f80014860a929a3af0bc","changes":{"locator":"lecture-01.pdf p. 5"},"claim_evidence":{"claim_id":"covers:route-b2f1f80014860a929a3af0bc","evidence":[{"kind":"quote","ref":"material://source-demo-book/lecture-01.pdf","text":"Expected value, page 5 of 24: E of X brackets the variable","page":5}]}}' k7
ok
```
```scrut
$ a unit.plan.revise '{"unit_id":"unit-demo-l01","record":{"plan_contract":{"version":1,"plan_template_version":1},"route_changes":{"add":[{"source_id":"source-v","route":{"id":"route-v","unit_id":"unit-demo-l01","title":"V","format":"video","angle":"A.","angle_detail":"D.","covers":["knowledge-demo-expectation"],"depth":"intuition","scope":"complementary","locator":"12:30–15:10","url":"http://a.b"}}]},"claim_evidence":[{"claim_id":"covers:route-v","evidence":[{"kind":"external","ref":"http://a.b","note":"x"}]}]}}' k8
ok
```
