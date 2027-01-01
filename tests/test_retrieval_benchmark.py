"""R3 retrieval benchmark harness (tools/retrieval_benchmark.py).

Pure scoring and the EVALUATION-PROTOCOL §2.3 default rule on hand-made
answers, gold validation, and one end-to-end run of arm L over a tiny indexed
world: one table, and with ``--aggregate-only`` no query, row id or per-row
result anywhere in the output.
"""

from __future__ import annotations

import json
import math
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_material_search_index as builder  # noqa: E402
import material_text  # noqa: E402
import retrieval_benchmark as bench  # noqa: E402
from conftest import build_mini_repo  # noqa: E402
from repo_builders import write_yaml  # noqa: E402
from test_research_memory import BOOK, MLE_PDF, OTHER_BOOK, _setup_world  # noqa: E402

needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None,
                                     reason="pdftotext missing")
SHA_A = "a" * 64
SHA_B = "b" * 64


def _target(sha: str = SHA_A, path: str = "src/a.pdf", pages: tuple[int, ...] = (3,),
            source: str = "source-a") -> bench.Target:
    return bench.Target(source, path, sha, frozenset(pages))


def _row(outcome: str = "hit", subgroup: str = "exact", scope: str | None = None,
         targets: tuple[bench.Target, ...] = (), outside: tuple[bench.Target, ...] = (),
         row_id: str = "q-1") -> bench.GoldRow:
    return bench.GoldRow(row_id, subgroup, "a query", scope, outcome, targets, outside)


def _hit(sha: str = SHA_A, path: str = "src/a.pdf", page: int = 3,
         pages: tuple[int, ...] = ()) -> bench.Hit:
    return bench.Hit(sha, path, page, frozenset(pages or (page,)))


def _answer(*hits: bench.Hit, state: str | None = None, ms: float = 5.0) -> bench.Answer:
    return bench.Answer(tuple(hits), state, ms)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def test_rank_needs_the_file_identity_and_a_target_page():
    target = _target(pages=(3, 4))
    hits = [_hit(SHA_B, "src/b.pdf"), _hit(page=9, pages=(9, 4)), _hit(page=3)]
    assert bench.first_match_rank(hits, [target], 10) == 2, "a grouped page counts"
    assert bench.first_match_rank(hits, [target], 1) is None, "only the first k count"
    assert not bench.exact_locator_at_1(hits, [target])
    assert bench.exact_locator_at_1([_hit(page=4)], [target])
    # The same bytes under another path are not the gold file.
    assert bench.first_match_rank([_hit(path="other/copy.pdf")], [target], 10) is None
    score = bench.score_row(_row(targets=(target,)), _answer(_hit(path="other/copy.pdf")),
                            {}, 10)
    assert score.identity_mismatch == 1 and not score.passed


def test_negatives_distinguish_an_empty_scope_from_an_irrelevant_one():
    members = {"source-a": frozenset({"src/a.pdf"})}
    outside = (_target(SHA_B, "src/b.pdf", source="source-b"),)
    empty = _row("empty-eligible-scope", "negative", "source-a", outside=outside)
    assert bench.score_row(empty, _answer(state="unavailable"), members, 10).passed
    assert not bench.score_row(empty, _answer(state="indexed"), members, 10).passed, (
        "an eligible scope is not an empty one")

    nothing = _row("no-supporting-hit", "negative", "source-a", outside=outside)
    assert bench.score_row(nothing, _answer(_hit(), state="indexed"), members, 10).passed
    assert not bench.score_row(nothing, _answer(state="not-indexed"), members, 10).passed
    leaked = bench.score_row(nothing, _answer(_hit(SHA_B, "src/b.pdf"), state="indexed"),
                             members, 10)
    assert not leaked.passed and leaked.leaked == 1


def test_group_metrics_and_percentiles():
    scores = [bench.RowScore(f"q{i}", "exact", "hit", rank, rank == 1, rank is not None,
                             0, 0, float(i)) for i, rank in enumerate([1, 2, 6, None], 1)]
    m = bench.group_metrics(scores)
    assert (m.n, m.recall_at_5, m.recall_at_10, m.exact_locator_at_1) == (4, 0.5, 0.75, 0.25)
    assert m.mrr_at_10 == pytest.approx((1 + 1 / 2 + 1 / 6) / 4)
    assert bench._percentile([1.0, 2.0, 3.0, 4.0], 0.95) == 4.0
    assert bench._percentile([], 0.5) == 0.0


def test_ndcg_counts_each_target_page_once_and_respects_k():
    target = _target(pages=(3, 4))
    hits = [_hit(page=9), _hit(page=4), _hit(page=4), _hit(page=3)]
    ideal = 1 + 1 / math.log2(3)
    assert bench.ndcg_at_10(hits, [target], 10) == pytest.approx(
        (1 / math.log2(3) + 1 / math.log2(5)) / ideal)
    assert bench.ndcg_at_10(hits, [target], 3) == pytest.approx((1 / math.log2(3)) / ideal)
    assert bench.ndcg_at_10([_hit(page=3)], [_target(pages=(3,))], 10) == 1.0
    assert bench.ndcg_at_10([_hit(page=9)], [target], 10) == 0.0
    assert bench.ndcg_at_10([_hit(path="other/copy.pdf", page=4)], [target], 10) == 0.0
    assert bench.ndcg_at_10([], [target], 10) == 0.0


def test_score_row_reports_ndcg_and_summarise_reports_fallbacks():
    target = _target(pages=(3,))
    hit = bench.score_row(_row(targets=(target,)), _answer(_hit(page=3)), {}, 10)
    miss = bench.score_row(_row(targets=(target,)), _answer(_hit(page=9)), {}, 10)
    assert hit.ndcg_at_10 == 1.0 and miss.ndcg_at_10 == 0.0
    fallback = bench.RowScore("q-2", "exact", "hit", 2, False, True, 0, 0, 2.0,
                              retrieval_mode="lexical-fallback", ndcg_at_10=0.5)
    metrics = bench.group_metrics([hit, fallback])
    assert metrics.ndcg_at_10 == pytest.approx(0.75)
    result = bench.summarise("H-CC30", [hit, fallback], 100.0)
    assert result.fallbacks == 1 and result.fallback_rate == 0.5


def test_paired_delta_table_reports_rank_and_ndcg_changes():
    target = _target(pages=(3,))
    base = bench.score_row(_row(targets=(target,)), _answer(_hit(page=9), _hit(page=3)), {}, 10)
    better = bench.score_row(_row(targets=(target,)), _answer(_hit(page=3)), {}, 10)
    results = {"L": bench.summarise("L", [base], 100.0),
               "H-CC30": bench.summarise("H-CC30", [better], 100.0)}
    table = bench.render_deltas(results)
    assert "| q-1 | exact | H-CC30 |" in table
    assert "| 2 | 1 | -1 |" in table
    assert "| +36.9 |" in table
    assert bench.render_deltas({"L": results["L"]}) == ""


def _result(arm: str, recall10: float, exact_loc: float, *, negatives: set[str],
            leaked: int = 0, rss: float = 300.0, p95: float = 50.0,
            mrr: float = 0.5) -> bench.ArmResult:
    metrics = bench.GroupMetrics(10, recall10, recall10, mrr, exact_loc)
    rows = [bench.RowScore(i, "negative", "no-supporting-hit", None, False, True, 0, 0, 1.0)
            for i in sorted(negatives)]
    return bench.ArmResult(arm, metrics, {g: metrics for g in bench.POSITIVE_SUBGROUPS},
                           len(negatives), len(negatives), leaked, 0, p95 / 2, p95, rss, rows)


def test_default_rule_applies_every_protocol_condition():
    base = _result("L", 0.6, 0.9, negatives={"n1", "n2"})
    good = _result("H-CC30", 0.7, 0.89, negatives={"n1", "n2"})
    assert bench.default_decision({"L": base})[0] == "L"
    chosen, verdicts = bench.default_decision({"L": base, "H-CC30": good})
    assert chosen == "H-CC30" and verdicts[0].promoted

    cases = {
        "recall@10": _result("H-CC30", 0.6, 0.9, negatives={"n1", "n2"}),
        "exact-locator": _result("H-CC30", 0.8, 0.88, negatives={"n1", "n2"}),
        "scoped negative": _result("H-CC30", 0.8, 0.9, negatives={"n1"}),
        "leaks": _result("H-CC30", 0.8, 0.9, negatives={"n1", "n2"}, leaked=1),
        "RSS": _result("H-CC30", 0.8, 0.9, negatives={"n1", "n2"}, rss=2560.0),
        "P95": _result("H-CC30", 0.8, 0.9, negatives={"n1", "n2"}, p95=300.0),
    }
    for needle, cand in cases.items():
        chosen, (verdict,) = bench.default_decision({"L": base, "H-CC30": cand})
        assert chosen == "L" and not verdict.promoted
        assert any(needle in reason for reason in verdict.failed), (needle, verdict)

    better = _result("H-CC50", 0.8, 0.9, negatives={"n1", "n2"})
    assert bench.default_decision({"L": base, "H-CC30": good, "H-CC50": better})[0] == "H-CC50"
    for arm in ("KG", "H-CC30+KG", "D"):
        diagnostic = _result(arm, 1.0, 1.0, negatives={"n1", "n2"})
        chosen, _ = bench.default_decision({"L": base, "H-CC30": good, arm: diagnostic})
        assert chosen == "H-CC30"
    assert bench.default_decision({"L": base, "H-CC30": good}, k=5)[0] == "L"


# ---------------------------------------------------------------------------
# Gold validation
# ---------------------------------------------------------------------------


def _gold_row(**over: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "q-1", "subgroup": "exact", "query": "q", "scope": None,
        "expected": {"outcome": "hit", "targets": [
            {"source_id": "s", "material_relpath": "s/a.pdf", "sha256": SHA_A, "pages": [1]}]},
    }
    row.update(over)
    return row


@pytest.mark.parametrize(("over", "needle"), [
    ({"extra": 1}, "unknown fields"),
    ({"subgroup": "other"}, "subgroup"),
    ({"expected": {"outcome": "hit", "targets": []}}, "at least one target"),
    ({"subgroup": "negative", "expected": {"outcome": "no-supporting-hit", "targets": []}},
     "scoped"),
    ({"expected": {"outcome": "hit", "targets": [
        {"source_id": "s", "material_relpath": "s/a.pdf", "sha256": "x", "pages": [1]}]}},
     "sha256"),
    ({"expected": {"outcome": "no-supporting-hit", "targets": []}}, "negative rows"),
])
def test_gold_refuses_ambiguous_rows(over, needle):
    with pytest.raises(bench.GoldError, match=needle):
        bench.parse_gold({"rows": [_gold_row(**over)]})
    with pytest.raises(bench.GoldError, match="unique"):
        bench.parse_gold({"rows": [_gold_row(), _gold_row()]})


# ---------------------------------------------------------------------------
# End to end: arm L over a tiny indexed world
# ---------------------------------------------------------------------------


def _sha(world: Path, relpath: str) -> str:
    import hashlib

    return hashlib.sha256((world.parent / "materials" / relpath).read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def indexed_world() -> Path:
    container = Path(tempfile.mkdtemp(prefix="los-r3-bench-"))
    root = _setup_world(build_mini_repo(container))
    sources_path = root / "sources" / "sources.yaml"
    data = yaml.safe_load(sources_path.read_text(encoding="utf-8"))
    base = data["sources"][0]
    data["sources"] += [
        {**{k: v for k, v in base.items() if k != "material"},
         "id": "source-metadata-only", "title": "Metadata only"},
        {**{k: v for k, v in base.items() if k != "material"},
         "id": "source-other", "title": "Other", "material": "material://source-other"},
    ]
    write_yaml(sources_path, data)
    # material:// resolves through materials/.flat, as for source-demo-book.
    (root.parent / "materials" / ".flat" / "source-other").symlink_to(Path("..") / "source-other")
    if shutil.which("pdftotext") is not None:
        assert material_text.main([
            "--cache-dir", str(root / "generated" / ".text-cache"),
            "--manifest", str(root / "records" / "materials-manifest.yaml"),
            "--materials-root", str(root.parent / "materials")]) == 0
        builder.build_index_generation(root)
    yield root
    shutil.rmtree(container, ignore_errors=True)


def _gold(world: Path) -> dict[str, object]:
    # The fixture PDF writer keeps only the start of a long line, so queries
    # use words that page 11's extracted text really holds.
    mle = {"source_id": "source-demo-book", "material_relpath": MLE_PDF,
           "sha256": _sha(world, MLE_PDF), "pages": [11]}
    book = {"source_id": "source-demo-book", "material_relpath": BOOK,
            "sha256": _sha(world, BOOK), "pages": [2]}
    return {"rows": [
        {"id": "q-table", "subgroup": "exact",
         "query": "Table 5 improvement failure", "scope": None,
         "expected": {"outcome": "hit", "targets": [dict(mle)]}},
        {"id": "q-book", "subgroup": "paraphrase", "query": "validation score empirical ablation",
         "scope": {"source": "source-demo-book"},
         "expected": {"outcome": "hit", "targets": [dict(book)]}},
        {"id": "q-empty", "subgroup": "negative",
         "query": "Table 5 improvement failure",
         "scope": {"source": "source-metadata-only"},
         "expected": {"outcome": "empty-eligible-scope", "targets": []},
         "evidence_outside_scope": [dict(mle)]},
        {"id": "q-elsewhere", "subgroup": "negative",
         "query": "Table 5 improvement failure",
         "scope": {"source": "source-other"},
         "expected": {"outcome": "no-supporting-hit", "targets": []},
         "evidence_outside_scope": [dict(mle)]},
    ]}


@needs_pdftotext
def test_arm_l_end_to_end_and_aggregate_only_hides_rows(indexed_world, tmp_path, capsys, monkeypatch):
    from learning_os.store.materials import search_index

    monkeypatch.setattr(search_index, "DEFAULT_RETRIEVAL_MODE", "hybrid")
    gold = tmp_path / "gold.yaml"
    gold.write_text(yaml.safe_dump(_gold(indexed_world), sort_keys=False), encoding="utf-8")
    assert (indexed_world.parent / "materials" / OTHER_BOOK).is_file()

    out = tmp_path / "dev.json"
    assert bench.main(["--gold", str(gold), "--repo-root", str(indexed_world),
                       "--arm", "L", "--no-isolate", "--out", str(out)]) == 0
    shown = capsys.readouterr().out
    assert "q-table" in shown, "dev mode prints per-row lines"
    assert "nDCG@10" in shown and "fallback %" in shown
    result = json.loads(out.read_text(encoding="utf-8"))
    lexical = result["arms"]["L"]
    assert result["default"] == "L"
    assert lexical["overall"]["recall_at_10"] == 1.0, lexical["rows"]
    assert lexical["overall"]["ndcg_at_10"] > 0
    assert lexical["subgroups"]["exact"]["exact_locator_at_1"] == 1.0
    assert (lexical["negatives_passed"], lexical["negatives_n"]) == (2, 2), lexical["rows"]
    assert lexical["leaked_hits"] == 0
    assert lexical["fallbacks"] == 0 and lexical["retrieval_modes"] == ["lexical"]

    hidden = tmp_path / "held.json"
    assert bench.main(["--gold", str(gold), "--repo-root", str(indexed_world),
                       "--arm", "L", "--aggregate-only", "--out", str(hidden)]) == 0
    shown = capsys.readouterr().out
    for row in _gold(indexed_world)["rows"]:  # type: ignore[union-attr]
        assert row["id"] not in shown and row["query"] not in shown
    assert "Default (EVALUATION-PROTOCOL §2.3): **L**" in shown
    assert "nDCG@10" in shown and "nDCG delta" not in shown
    held = json.loads(hidden.read_text(encoding="utf-8"))
    assert "rows" not in held["arms"]["L"]
    assert held["arms"]["L"]["fallbacks"] == 0
    assert held["arms"]["L"]["peak_rss_mib"] > 0, "the spawned arm reports its own RSS"
    assert "q-table" not in hidden.read_text(encoding="utf-8")


@needs_pdftotext
@pytest.mark.parametrize("arm", ["D", "H-CC30", "H-CC30+KG"])
def test_benchmark_fails_closed_when_dense_arm_falls_back(indexed_world, arm):
    rows = bench.parse_gold(_gold(indexed_world))
    with pytest.raises(RuntimeError, match=r"lexical-fallback \(semantic index: missing\)"):
        bench.run_arm(arm, indexed_world, rows, 10)


def test_scoring_uses_verified_physical_copy():
    payload = {"sha256": SHA_A, "page": 3, "material": "old.pdf",
               "material_reference": {"material": "src/a.pdf"}}
    hits = bench._hits_from([payload])
    assert bench.exact_locator_at_1(hits, [_target()])
    assert not bench.exact_locator_at_1(hits, [_target(path="old.pdf")])


@needs_pdftotext
def test_gold_that_does_not_fit_the_world_refuses(indexed_world, tmp_path, capsys):
    data = _gold(indexed_world)
    data["rows"][0]["expected"]["targets"][0]["source_id"] = "source-other"  # type: ignore[index]
    gold = tmp_path / "gold.yaml"
    gold.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert bench.main(["--gold", str(gold), "--repo-root", str(indexed_world),
                       "--aggregate-only"]) == 2
    err = capsys.readouterr().err
    assert "1 gold target(s)" in err and MLE_PDF not in err
