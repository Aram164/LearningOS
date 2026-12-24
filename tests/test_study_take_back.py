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
