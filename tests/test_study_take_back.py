"""Step 3 take-back, rejection, restore and the kept list (STEP-3 3.3)."""

from __future__ import annotations

from pathlib import Path

import yaml
from gateway_helpers import approved_v2_call
from repo_builders import run_los
from test_study_save import _explanation_item, _seal_and_submit, _study_repo

from learning_os.store.loader import parse_frontmatter


def _save(root: Path, payload: dict, key: str, tmp_path: Path):
    code, out, err = _seal_and_submit(
        root, payload, key, capability="study.save", tmp_path=tmp_path,
    )
    assert code == 0, out + err
    return __import__("json").loads(out)["result"]


def _takeback(
    root: Path, payload: dict, key: str, tmp_path: Path,
    *, capability: str = "study.take-back",
):
    return _seal_and_submit(
        root, payload, key, capability=capability, tmp_path=tmp_path,
    )


def _connection_item(prefix: str, **overrides: object) -> dict:
    item: dict = {
        "type": "connection", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "variance uses the mean",
        "page": f"{prefix}:2",
        "quote": "conditional expectation and maximum likelihood",
    }
    item.update(overrides)
    return item


def test_take_back_run_withdraws_both_and_can_itself_be_taken_back(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    saved = _save(root, {"run": "run-20261224-1a2b3c4d", "items": [
        _explanation_item(prefix),
        _connection_item(prefix),
        {"type": "guess", "from": "Expected value", "kind": "contrasts-with",
         "to": "Variance", "reason": "seems connected"},
    ]}, "tb-save", tmp_path)
    note_id = next(row["id"] for row in saved["notes"] if row["type"] == "explanation")
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    before = note_path.read_bytes()
    conn_name = "concept-variance.motivates.concept-expected-value"
    rel_path = root / "knowledge/concept-relations.yaml"
    before_rows = yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
    before_conn = next(r for r in before_rows if f"{r['from']}.{r['type']}.{r['to']}" == conn_name)

    code, out, err = _takeback(
        root, {"run": "run-20261224-1a2b3c4d", "run_id": "run-20261224-aaaaaaaa"},
        "tb-take", tmp_path,
    )
    assert code == 0, out + err
    result = __import__("json").loads(out)["result"]
    assert result["action"] == "take-back"
    meta, _body = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    assert meta["state"] == "deprecated"
    assert meta["semantic_review"] == "unreviewed"
    rows = yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
    conn = next(r for r in rows if f"{r['from']}.{r['type']}.{r['to']}" == conn_name)
    assert conn["status"] == "retracted"
    assert conn["status_reason"] == "taken back"
    guess = next(r for r in rows if r.get("context") == "Guess: seems connected")
    assert guess["origin"] == "aram"
    assert "status" not in guess
    # Ordinary readable replies and search omit both; both still open by ID.
    inspect = run_los(root, "inspect", "Expected value", "--text")
    assert "Why two paths add" not in inspect.stdout
    assert "variance uses the mean" not in inspect.stdout
    content_search = run_los(
        root, "search", "Why two paths add", "--type", "note", "--content", "--json",
    )
    assert content_search.returncode == 0, content_search.stderr
    assert __import__("json").loads(content_search.stdout)["total"] == 0
    meta_search = run_los(root, "search", "Expected value", "--type", "note", "--json")
    assert meta_search.returncode == 0, meta_search.stderr
    assert note_id not in meta_search.stdout
    read = run_los(root, "note-read", note_id)
    assert read.returncode == 0 and "Why two paths add" in read.stdout
    # Taking back the take-back brings both back with identical note bytes.
    code, out, err = _takeback(
        root, {"run": "run-20261224-aaaaaaaa", "run_id": "run-20261224-bbbbbbbb"},
        "tb-undo", tmp_path,
    )
    assert code == 0, out + err
    assert note_path.read_bytes() == before
    rows_after = yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
    restored = next(r for r in rows_after if f"{r['from']}.{r['type']}.{r['to']}" == conn_name)
    assert restored == before_conn


def test_take_back_leaves_pinned_and_restored_connections(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    _save(root, {"run": "run-20261224-22222222", "items": [
        _explanation_item(prefix), _connection_item(prefix),
    ]}, "pin-save", tmp_path)
    conn_name = "concept-variance.motivates.concept-expected-value"
    rel_path = root / "knowledge/concept-relations.yaml"
    old = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    pinned = {**old, "pinned": True}
    result = approved_v2_call(
        root, capability="concept.relations.change",
        payload={"change": {"operations": [
            {"action": "replace", "old": old, "new": pinned},
        ]}},
        artifact_ids=["registry-concept-relations"], idempotency_key="pin-conn",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    code, out, err = _takeback(
        root, {"run": "run-20261224-22222222"}, "pin-take", tmp_path,
    )
    assert code == 0, out + err
    result_json = __import__("json").loads(out)["result"]
    assert conn_name in [stay["id"] for stay in result_json["stays"]]
    assert len(result_json["changed_ids"]) == 1
    row = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    assert row.get("pinned") is True and row.get("status", "active") == "active"


def test_rejected_and_restored_connection_stays_when_run_taken_back(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    _save(root, {"run": "run-20261224-33333333", "items": [
        _explanation_item(prefix), _connection_item(prefix),
    ]}, "rr-save", tmp_path)
    conn_name = "concept-variance.motivates.concept-expected-value"
    code, out, err = _takeback(
        root, {"ids": [conn_name], "rejected": True}, "rr-reject", tmp_path,
    )
    assert code == 0, out + err
    rel_path = root / "knowledge/concept-relations.yaml"
    row = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    assert row["status"] == "vetoed" and row["status_reason"] == "rejected by Aram"
    code, out, err = _takeback(
        root, {"ids": [conn_name], "restore": True}, "rr-restore", tmp_path,
    )
    assert code == 0, out + err
    code, out, err = _takeback(
        root, {"run": "run-20261224-33333333"}, "rr-take", tmp_path,
    )
    assert code == 0, out + err
    result_json = __import__("json").loads(out)["result"]
    assert conn_name in [stay["id"] for stay in result_json["stays"]]
    row = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    assert row.get("status", "active") == "active"


def test_rejection_blocks_pair_pages_and_exercise_and_takeback_can_return(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    saved = _save(root, {"run": "run-20261224-44444444", "items": [
        _explanation_item(prefix), _connection_item(prefix),
    ]}, "rej-save", tmp_path)
    note_id = next(row["id"] for row in saved["notes"] if row["type"] == "explanation")
    conn_name = "concept-variance.motivates.concept-expected-value"
    code, out, err = _takeback(
        root, {"ids": [note_id, conn_name], "rejected": True}, "rej-now", tmp_path,
    )
    assert code == 0, out + err
    meta, _ = parse_frontmatter(
        (root / "knowledge/notes/mathematics" / f"{note_id}.md").read_text(encoding="utf-8"),
        root / "knowledge/notes/mathematics" / f"{note_id}.md",
    )
    assert meta["state"] == "deprecated"
    assert meta["semantic_review"] == "user-reviewed"

    # Rejected connection: both directions and another kind are refused.
    for from_name, kind, to_name in (
        ("Expected value", "generalizes", "Variance"),
        ("Variance", "contrasts-with", "Expected value"),
    ):
        code, out, err = _seal_and_submit(root, {"items": [{
            "type": "connection", "from": from_name, "kind": kind, "to": to_name,
            "reason": "reason", "page": f"{prefix}:2",
            "quote": "conditional expectation and maximum likelihood",
        }]}, f"rej-conn-{kind}", tmp_path=tmp_path)
        assert code != 0 and "Aram threw this out on " in err, out + err

    # Rejected explanation: overlapping pages of the same file/topic are refused.
    code, out, err = _seal_and_submit(root, {"items": [
        _explanation_item(prefix, title="Again", pages=[f"{prefix}:1-2"]),
    ]}, "rej-expl", tmp_path=tmp_path)
    assert code != 0 and "Aram threw this out on " in err, out + err

    # Rejected exercise: same place and number, or same text, are refused.
    exercise = {
        "type": "exercise", "about": "Expected value", "task": "Prove the claim.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "Sheet 1", "number": "7",
    }
    code, out, err = _seal_and_submit(root, {"items": [exercise]}, "ex-save", tmp_path=tmp_path)
    assert code == 0, out + err
    ex_id = __import__("json").loads(out)["result"]["notes"][0]["id"]
    code, out, err = _takeback(
        root, {"ids": [ex_id], "rejected": True}, "ex-rej", tmp_path,
    )
    assert code == 0, out + err
    code, out, err = _seal_and_submit(root, {"items": [
        {**exercise, "task": "Another task."},
    ]}, "ex-same-place", tmp_path=tmp_path)
    assert code != 0 and "Aram threw this out on " in err, out + err
    code, out, err = _seal_and_submit(root, {"items": [
        {**exercise, "place": "Sheet 2", "number": "8"},
    ]}, "ex-same-text", tmp_path=tmp_path)
    assert code != 0 and "Aram threw this out on " in err, out + err

    # Only taken back (not rejected) can be kept again.
    again = _explanation_item(
        prefix, about="Variance", also=[], title="A variance note",
        shows="how variance measures squared spread around the mean.",
        needs="the definition of variance.",
        leaves_out="the finite-second-moment check.",
        compared=[{"with": "note-demo", "says": "unrelated"}],
    )
    _save(root, {"run": "run-20261224-55555555", "items": [again]}, "again-save", tmp_path)
    code, out, err = _takeback(
        root, {"run": "run-20261224-55555555"}, "again-take", tmp_path,
    )
    assert code == 0, out + err
    code, out, err = _seal_and_submit(root, {"items": [again]}, "again-resave", tmp_path=tmp_path)
    assert code == 0, out + err


def test_hand_edit_and_reclassified_connection_stay_and_are_named(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    saved = _save(root, {"run": "run-20261224-66666666", "items": [
        _explanation_item(prefix), _connection_item(prefix),
    ]}, "edit-save", tmp_path)
    note_id = next(row["id"] for row in saved["notes"] if row["type"] == "explanation")
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    edited = note_path.read_text(encoding="utf-8") + "\nMy own added sentence.\n"
    note_path.write_text(edited, encoding="utf-8")
    # Reclassify the connection before the run is taken back.
    conn_name = "concept-variance.motivates.concept-expected-value"
    rel_path = root / "knowledge/concept-relations.yaml"
    old = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    new = {**old, "type": "generalizes"}
    res = approved_v2_call(
        root, capability="concept.relations.change",
        payload={"change": {"operations": [{"action": "replace", "old": old, "new": new}]}},
        artifact_ids=["registry-concept-relations"], idempotency_key="reclassify",
    )
    assert res.returncode == 0, res.stdout + res.stderr
    code, out, err = _takeback(
        root, {"run": "run-20261224-66666666"}, "edit-take", tmp_path,
    )
    assert code != 0 and "nothing to take back" in err, out + err
    assert "Why two paths add was changed by you on " in err, err
    # Both stay, named in the kept preview.
    kept = run_los(root, "study-kept", "--text")
    assert kept.returncode == 0, kept.stderr
    assert "Stays if taken back:" in kept.stdout
    assert "Why two paths add" in kept.stdout
    assert "changed by you on " in kept.stdout
    assert note_path.read_text(encoding="utf-8") == edited


def test_study_kept_lists_runs_paragraph_and_next(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    _save(root, {"run": "run-20261224-77777777", "items": [
        _explanation_item(prefix),
        _connection_item(prefix),
    ]}, "kept-save", tmp_path)
    result = run_los(root, "study-kept", "--text")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert out.splitlines()[0] == "Kept by agents, newest first: 1 runs."
    assert "run-20261224-77777777 · " in out
    assert "Why two paths add · explanation · Expected value · note-expected-value-why-two-paths-add" in out
    assert "Variance leads to Expected value · connection" in out
    assert "Taking back a run withdraws everything the run added, in all its saves." in out
    assert 'Next: `study.take-back in "proposal", with a run or with single IDs`' in out
    empty = run_los(root, "study-kept", "--text", "--before", "run-20261224-77777777")
    assert empty.returncode == 0
    assert empty.stdout.startswith("Kept by agents, newest first: none yet.")


def test_restore_three_connections_in_one_transaction_with_split_registries(
    mini_repo: Path, tmp_path: Path,
) -> None:

    from learning_os.app.handlers.study import _connection_fingerprint

    root, _sha, prefix = _study_repo(mini_repo)
    single = root / "knowledge/concept-relations.yaml"
    folder = root / "knowledge/concept-relations"
    folder.mkdir(parents=True, exist_ok=True)
    single.unlink()
    def _retracted(kind: str) -> dict:
        return {
            "from": "concept-variance", "type": kind, "to": "concept-expected-value",
            "status": "retracted", "status_reason": "taken back",
        }
    (folder / "a.yaml").write_text(yaml.safe_dump({"relations": [
        _retracted("motivates"),
    ]}, sort_keys=False), encoding="utf-8")
    (folder / "b.yaml").write_text(yaml.safe_dump({"relations": [
        _retracted("derives"), _retracted("generalizes"),
    ]}, sort_keys=False), encoding="utf-8")
    items = [
        {"type": "connection", "from": "Variance", "kind": kind, "to": "Expected value",
         "reason": f"reason {kind}", "page": f"{prefix}:2",
         "quote": "conditional expectation and maximum likelihood"}
        for kind in ("motivates", "derives", "generalizes")
    ]
    saved = _save(root, {"run": "run-20261224-abcabcab", "items": items}, "split-save", tmp_path)
    conn_names = [f"concept-variance.{kind}.concept-expected-value"
                  for kind in ("motivates", "derives", "generalizes")]
    assert sorted(saved["connections"][i]["id"] for i in range(3)) == sorted(conn_names)
    original_rows = {}
    for name in conn_names:
        for path in (folder / "a.yaml", folder / "b.yaml"):
            rows = yaml.safe_load(path.read_text(encoding="utf-8"))["relations"]
            for row in rows:
                if f"{row['from']}.{row['type']}.{row['to']}" == name:
                    original_rows[name] = row
    assert len(original_rows) == 3

    code, out, err = _takeback(
        root, {"run": "run-20261224-abcabcab", "run_id": "run-20261224-defdefde"},
        "split-take", tmp_path,
    )
    assert code == 0, out + err
    for path in (folder / "a.yaml", folder / "b.yaml"):
        for row in yaml.safe_load(path.read_text(encoding="utf-8"))["relations"]:
            name = f"{row['from']}.{row['type']}.{row['to']}"
            if name in conn_names:
                assert row["status"] == "retracted"

    code, out, err = _takeback(
        root, {"run": "run-20261224-defdefde", "run_id": "run-20261224-fefefefe"},
        "split-restore", tmp_path,
    )
    assert code == 0, out + err
    restored_rows = {}
    for path in (folder / "a.yaml", folder / "b.yaml"):
        for row in yaml.safe_load(path.read_text(encoding="utf-8"))["relations"]:
            name = f"{row['from']}.{row['type']}.{row['to']}"
            if name in conn_names:
                restored_rows[name] = row
    assert restored_rows == original_rows
    assert len(restored_rows) == 3
    # Every item reported in the restore receipt matches the final persisted row.
    restored_receipt = [
        row for row in _receipts_rows(root)
        if row["capability"] == "study.take-back"
        and row["metadata"]["run"]["id"] == "run-20261224-fefefefe"
    ][0]
    receipt_items = {
        item["id"]: item["sha256"]
        for item in restored_receipt["metadata"]["run"]["items"]
    }
    assert set(receipt_items) == set(conn_names)
    for name in conn_names:
        assert receipt_items[name] == _connection_fingerprint(restored_rows[name])
    watched = {row["path"] for row in restored_receipt["writes"]}
    assert "knowledge/concept-relations/a.yaml" in watched
    assert "knowledge/concept-relations/b.yaml" in watched


def _receipts_rows(root: Path) -> list[dict]:
    return [
        yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted((root / "operations/transactions").glob("transaction-*.yaml"))
    ]


def test_contribution_history_save_takeback_restore_modify_and_kept_view(
    mini_repo: Path, tmp_path: Path,
) -> None:
    from learning_os.store.loader import parse_frontmatter

    root, _sha, prefix = _study_repo(mini_repo)
    saved = _save(root, {"run": "run-20261224-90909090", "items": [
        _explanation_item(prefix),
    ]}, "hist-save", tmp_path)
    note_id = saved["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    code, out, err = _takeback(
        root, {"run": "run-20261224-90909090", "run_id": "run-20261224-91919191"},
        "hist-take", tmp_path,
    )
    assert code == 0, out + err
    kept1 = run_los(root, "study-kept", "--text")
    assert "taken back on " in kept1.stdout
    code, out, err = _takeback(
        root, {"run": "run-20261224-91919191", "run_id": "run-20261224-92929292"},
        "hist-restore", tmp_path,
    )
    assert code == 0, out + err
    kept2 = run_los(root, "study-kept", "--text")
    assert "taken back on " not in kept2.stdout
    assert run_los(root, "inspect", "Expected value", "--text").returncode == 0
    # Modify after restore; a later take-back must preserve the user's revision.
    note_path.write_text(
        note_path.read_text(encoding="utf-8") + "\nMy own revision.\n", encoding="utf-8",
    )
    code, out, err = _takeback(
        root, {"run": "run-20261224-90909090", "run_id": "run-20261224-93939393"},
        "hist-retake", tmp_path,
    )
    assert code != 0 and "nothing to take back" in err, out + err
    meta, _ = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    assert meta["state"] == "rough"
    kept3 = run_los(root, "study-kept", "--text")
    assert "Stays if taken back:" in kept3.stdout
    assert note_id in kept3.stdout


def test_exercise_history_unavailable_preserves_withdrawal(
    mini_repo: Path, tmp_path: Path,
) -> None:
    from learning_os.store.loader import parse_frontmatter

    root, _sha, prefix = _study_repo(mini_repo)
    exercise = {
        "type": "exercise", "about": "Expected value", "task": "Keep me safe.",
        "solution": None, "solution_by": None, "origin": "agent",
        "place": "Sheet", "number": "1",
    }
    saved = _save(root, {"run": "run-20261224-a0a0a0a0", "items": [exercise]},
                  "ex-hist-save", tmp_path)
    note_id = saved["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    sidecar = root / "knowledge/practice-index.yaml"
    sidecar.write_text("items: [broken\n", encoding="utf-8")
    code, out, err = _takeback(
        root, {"run": "run-20261224-a0a0a0a0", "run_id": "run-20261224-a1a1a1a1"},
        "ex-hist-take", tmp_path,
    )
    assert code != 0 and "nothing to take back" in err, out + err
    meta, _ = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    assert meta["state"] == "rough"
    kept = run_los(root, "study-kept", "--text")
    assert "history unavailable (kept)" in kept.stdout


# ------------------------------------------------ a second page for a connection

CONNECTION = "concept-variance.motivates.concept-expected-value"
OTHER_PAGE = {"quote": "readable text on a page", "reason": "said again on another page"}


def _connection(root: Path) -> dict:
    rows = yaml.safe_load(
        (root / "knowledge/concept-relations.yaml").read_text(encoding="utf-8")
    )["relations"]
    return next(r for r in rows if f"{r['from']}.{r['type']}.{r['to']}" == CONNECTION)


def _keep_two_pages(root: Path, prefix: str, tmp_path: Path) -> tuple[dict, str]:
    """The connection as its first run kept it, and the ID of the page a second run added."""
    _save(root, {"run": "run-20261224-11111111", "items": [_connection_item(prefix)]},
          "page-one", tmp_path)
    first = _connection(root)
    saved = _save(root, {"run": "run-20261224-22222222", "items": [
        _connection_item(prefix, page=f"{prefix}:3", **OTHER_PAGE),
    ]}, "page-two", tmp_path)
    page_id = f"{CONNECTION}.{prefix}-p3"
    assert page_id in saved["created_ids"]
    return first, page_id


def test_another_page_strengthens_a_connection_and_the_same_page_does_not(
    mini_repo: Path, tmp_path: Path,
) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first, page_id = _keep_two_pages(root, prefix, tmp_path)
    row = _connection(root)
    assert [item["page"] for item in row["evidence"]] == [2, 3]
    # Everything but the added page stays, the first reason included.
    assert row["evidence"][0] == first["evidence"][0]
    assert {k: v for k, v in row.items() if k != "evidence"} == {
        k: v for k, v in first.items() if k != "evidence"
    }
    for page, words in ((2, "maximum likelihood with enough"), (3, "the reader can treat it")):
        code, out, err = _seal_and_submit(root, {"items": [
            _connection_item(prefix, page=f"{prefix}:{page}", quote=words),
        ]}, f"page-again-{page}", tmp_path=tmp_path)
        assert code != 0 and "exists already" in err, out + err
    kept = run_los(root, "study-kept")
    assert kept.returncode == 0, kept.stderr
    assert page_id in kept.stdout and "one more page: pdf p. 3" in kept.stdout


def test_take_back_of_a_page_removes_only_that_page(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first, page_id = _keep_two_pages(root, prefix, tmp_path)
    code, out, err = _takeback(
        root, {"run": "run-20261224-22222222", "run_id": "run-20261224-33333333"},
        "page-back", tmp_path,
    )
    assert code == 0, out + err
    assert _connection(root) == first
    # A page does not come back by itself; the connection is saved with it again.
    code, out, err = _takeback(
        root, {"run": "run-20261224-33333333"}, "page-undo", tmp_path,
    )
    assert code != 0 and "Save the connection with that page again." in err, out + err
    _save(root, {"items": [_connection_item(prefix, page=f"{prefix}:3", **OTHER_PAGE)]},
          "page-anew", tmp_path)
    assert [item["page"] for item in _connection(root)["evidence"]] == [2, 3]
    code, out, err = _takeback(root, {"ids": [page_id]}, "page-back-by-id", tmp_path)
    assert code == 0, out + err
    # With the later page gone the first run can be taken back as before.
    code, out, err = _takeback(
        root, {"run": "run-20261224-11111111"}, "first-back", tmp_path,
    )
    assert code == 0, out + err
    assert _connection(root)["status"] == "retracted"


def test_a_page_he_threw_out_is_not_added_again(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first, page_id = _keep_two_pages(root, prefix, tmp_path)
    code, out, err = _takeback(
        root, {"ids": [page_id], "rejected": True}, "page-out", tmp_path,
    )
    assert code == 0, out + err
    assert _connection(root) == first
    code, out, err = _seal_and_submit(root, {"items": [
        _connection_item(prefix, page=f"{prefix}:3", **OTHER_PAGE),
    ]}, "page-out-again", tmp_path=tmp_path)
    assert code != 0 and "Aram threw this out on " in err, out + err


def test_a_pinned_connection_takes_no_second_page(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    _save(root, {"items": [_connection_item(prefix)]}, "pin-save", tmp_path)
    path = root / "knowledge/concept-relations.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for row in data["relations"]:
        if f"{row['from']}.{row['type']}.{row['to']}" == CONNECTION:
            row["pinned"] = True
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    code, out, err = _seal_and_submit(root, {"items": [
        _connection_item(prefix, page=f"{prefix}:3", **OTHER_PAGE),
    ]}, "pin-second", tmp_path=tmp_path)
    assert code != 0 and "exists already" in err, out + err


def test_his_guess_takes_no_page_from_an_agent(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    _save(root, {"items": [{
        "type": "guess", "from": "Variance", "kind": "motivates",
        "to": "Expected value", "reason": "seems connected",
    }]}, "guess-save", tmp_path)
    guess = _connection(root)
    code, out, err = _seal_and_submit(
        root, {"items": [_connection_item(prefix)]}, "guess-page", tmp_path=tmp_path,
    )
    assert code != 0 and "exists already" in err, out + err
    assert _connection(root) == guess


def test_a_side_taken_back_ends_the_disagreement(mini_repo: Path, tmp_path: Path) -> None:
    root, _sha, prefix = _study_repo(mini_repo)
    first = _save(root, {"items": [_explanation_item(prefix)]}, "one-side", tmp_path)["created_ids"][0]
    _save(root, {"items": [_explanation_item(
        prefix, title="The other side", about="Variance", also=[],
        compared=[{"with": first, "says": "other convention", "why": "There n divides."}],
    )]}, "other-side", tmp_path)

    def shown() -> str:
        return run_los(root, "inspect", "Variance", "--text").stdout

    assert "Disagree:" in shown()
    code, out, err = _takeback(root, {"ids": [first]}, "one-side-back", tmp_path)
    assert code == 0, out + err
    assert "The other side" in shown() and "Disagree:" not in shown()


def test_take_back_bring_back_then_retake_and_reject_works_on_same_run(
    mini_repo: Path, tmp_path: Path,
) -> None:
    """After take-back -> bring-back of an untouched run, study-kept shows no false edit
    and both a second take-back and throwing it out for good succeed."""
    root, _sha, prefix = _study_repo(mini_repo)
    saved = _save(root, {"run": "run-20261224-c0c0c0c0", "items": [
        _explanation_item(prefix),
        _connection_item(prefix),
    ]}, "cycle-save", tmp_path)
    note_id = saved["notes"][0]["id"]
    note_path = root / "knowledge/notes/mathematics" / f"{note_id}.md"
    conn_name = "concept-variance.motivates.concept-expected-value"

    # 1. Take back
    code, out, err = _takeback(
        root, {"run": "run-20261224-c0c0c0c0", "run_id": "run-20261224-c1c1c1c1"},
        "cycle-take-1", tmp_path,
    )
    assert code == 0, out + err
    # 2. Bring back
    code, out, err = _takeback(
        root, {"run": "run-20261224-c0c0c0c0", "restore": True, "run_id": "run-20261224-c2c2c2c2"},
        "cycle-restore-1", tmp_path,
    )
    assert code == 0, out + err
    # study-kept must not falsely claim Aram edited the untouched restored items.
    kept = run_los(root, "study-kept", "--text")
    assert kept.returncode == 0, kept.stderr
    assert "Stays if taken back:" not in kept.stdout

    # 3. Take back a second time works cleanly.
    code, out, err = _takeback(
        root, {"run": "run-20261224-c0c0c0c0", "run_id": "run-20261224-c3c3c3c3"},
        "cycle-take-2", tmp_path,
    )
    assert code == 0, out + err
    # 4. Bring back again, then throw out for good (reject).
    code, out, err = _takeback(
        root, {"run": "run-20261224-c0c0c0c0", "restore": True, "run_id": "run-20261224-c4c4c4c4"},
        "cycle-restore-2", tmp_path,
    )
    assert code == 0, out + err
    code, out, err = _takeback(
        root, {"run": "run-20261224-c0c0c0c0", "rejected": True, "run_id": "run-20261224-c5c5c5c5"},
        "cycle-reject", tmp_path,
    )
    assert code == 0, out + err
    meta, _ = parse_frontmatter(note_path.read_text(encoding="utf-8"), note_path)
    assert meta["state"] == "deprecated"
    assert meta["semantic_review"] == "user-reviewed"
    rel_path = root / "knowledge/concept-relations.yaml"
    row = next(
        r for r in yaml.safe_load(rel_path.read_text(encoding="utf-8"))["relations"]
        if f"{r['from']}.{r['type']}.{r['to']}" == conn_name
    )
    assert row["status"] == "vetoed" and row["status_reason"] == "rejected by Aram"


def test_id_does_not_authorize_duplicate_withdrawal_or_rejected_work(mini_repo: Path, tmp_path: Path) -> None:
    root, _, prefix = _study_repo(mini_repo)
    item = _explanation_item(prefix)
    nid = _save(root, {"items": [item]}, "once", tmp_path)["notes"][0]["id"]
    for key, extra, ok in [("withdraw", {}, True), ("again", {}, False),
                           ("reject", {"rejected": True}, True), ("downgrade", {}, False),
                           ("restore", {"restore": True}, True)]:
        code, out, err = _takeback(root, {"ids": [nid], **extra}, key, tmp_path)
        assert (code == 0) == ok, out + err
        if key == "downgrade":
            changed = dict(item, about="Variance", also=[], title="Other title")
            code, out, err = _seal_and_submit(root, {"items": [changed]}, "relabel", tmp_path=tmp_path)
            assert code and "threw this out" in err, out + err


def test_rejection_matches_complete_fields_and_keeps_negations_and_bounds() -> None:
    from types import SimpleNamespace

    from learning_os.app.handlers.study import _same_rejected_claim

    saved = SimpleNamespace(body="- **Shows:** not continuous.\n- **Needs:** x > 10.\n- **Leaves out:** endpoints.")
    statement = {"shows": "not  continuous", "needs": "x > 10", "leaves_out": "endpoints"}
    assert _same_rejected_claim(saved, statement)
    assert not _same_rejected_claim(saved, dict(statement, shows="continuous"))
    assert not _same_rejected_claim(saved, dict(statement, needs="x > 1"))
