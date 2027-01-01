#!/usr/bin/env python3
"""Offline retrieval benchmark over a gold query set (R3, EVALUATION-PROTOCOL §2).

Runs each retrieval arm over the gold rows against one world's repository and
prints one table per run: Recall@5, Recall@10, MRR@10, nDCG@10 and
Exact-Locator@1 per arm and subgroup, scoped-negative outcomes, cross-scope
leakage, lexical fallback rate, P50/P95 query latency and each arm's peak RSS
(every arm runs in its own spawned process). Without ``--aggregate-only`` it also
prints the per-row lines and the paired per-row delta table against the
baseline arm.

``--aggregate-only`` prints the table and the protocol §2.3 default decision
only, never a query, a row id or a per-row result: the held-out set is scored
that way, once, after the configuration is frozen.

Reads the gold file, the world's records, its text cache and its search
index; writes nothing except ``--out``.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import resource
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from multiprocessing import get_context
from pathlib import Path

import yaml

from learning_os.domain.snapshot import Repo
from learning_os.store.contracts.write_scopes import WriteScopeError, guard_tool_output_path
from learning_os.store.materials.search_index import MEANING_SHARE, RetrievalMode, execute_search

SUBGROUPS = ("paraphrase", "exact", "crosslingual", "negative")
POSITIVE_SUBGROUPS = ("paraphrase", "exact", "crosslingual")
OUTCOMES = ("hit", "no-supporting-hit", "empty-eligible-scope")
ROW_FIELDS = frozenset({"id", "subgroup", "query", "scope", "expected", "origin",
                        "page_grep", "evidence_outside_scope"})
TARGET_FIELDS = frozenset({"source_id", "material_relpath", "sha256", "pages"})
# material.search scope states (search_index._scope_state): nothing eligible vs
# an eligible scope that may simply hold nothing relevant.
EMPTY_SCOPE_STATES = frozenset({"not-indexed", "unavailable", "empty-intersection"})
ELIGIBLE_SCOPE_STATES = frozenset({"indexed", "partial"})
DEFAULT_K = 10
BASELINE_ARM = "L"
# EVALUATION-PROTOCOL.md §2.3, applied mechanically.
MAX_EXACT_LOCATOR_DROP = 0.02
MAX_PEAK_RSS_MIB = 2.5 * 1024
MAX_P95_MS = 300.0
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class GoldError(ValueError):
    """The gold file is malformed or does not fit the world."""


# ---------------------------------------------------------------------------
# Gold rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    source_id: str
    material_relpath: str
    sha256: str
    pages: frozenset[int]


@dataclass(frozen=True)
class GoldRow:
    id: str
    subgroup: str
    query: str
    scope_source: str | None
    outcome: str
    targets: tuple[Target, ...]
    outside: tuple[Target, ...]


def _target(raw: object, where: str) -> Target:
    if not isinstance(raw, Mapping) or set(raw) != TARGET_FIELDS:
        raise GoldError(f"{where}: a target is exactly {{{', '.join(sorted(TARGET_FIELDS))}}}")
    pages = raw["pages"]
    if (not isinstance(pages, list) or not pages
            or any(not isinstance(p, int) or isinstance(p, bool) or p < 1 for p in pages)):
        raise GoldError(f"{where}: pages is a non-empty list of physical page numbers")
    sha = raw["sha256"]
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        raise GoldError(f"{where}: sha256 is 64 lowercase hex characters")
    for key in ("source_id", "material_relpath"):
        if not isinstance(raw[key], str) or not raw[key].strip():
            raise GoldError(f"{where}: {key} is a non-empty string")
    return Target(str(raw["source_id"]), str(raw["material_relpath"]), sha,
                  frozenset(pages))


def parse_gold(data: object) -> list[GoldRow]:
    """Validate the gold document's shape; refuse anything ambiguous."""
    if not isinstance(data, Mapping) or not isinstance(data.get("rows"), list):
        raise GoldError("a gold file is a mapping with a rows list")
    rows: list[GoldRow] = []
    seen: set[str] = set()
    for index, raw in enumerate(data["rows"]):
        where = f"rows[{index}]"
        if not isinstance(raw, Mapping):
            raise GoldError(f"{where}: a row is a mapping")
        unknown = set(raw) - ROW_FIELDS
        if unknown:
            raise GoldError(f"{where}: unknown fields {sorted(unknown)}")
        row_id, subgroup, query = raw.get("id"), raw.get("subgroup"), raw.get("query")
        if not isinstance(row_id, str) or not row_id or row_id in seen:
            raise GoldError(f"{where}: id is a unique non-empty string")
        seen.add(row_id)
        if subgroup not in SUBGROUPS:
            raise GoldError(f"{where}: subgroup is one of {', '.join(SUBGROUPS)}")
        if not isinstance(query, str) or not query.strip():
            raise GoldError(f"{where}: query is a non-empty string")
        scope = raw.get("scope")
        if scope is not None and (not isinstance(scope, Mapping) or set(scope) != {"source"}
                                  or not isinstance(scope["source"], str)):
            raise GoldError(f"{where}: scope is null or {{source: <source_id>}}")
        expected = raw.get("expected")
        if not isinstance(expected, Mapping) or set(expected) != {"outcome", "targets"}:
            raise GoldError(f"{where}: expected is {{outcome, targets}}")
        outcome = expected["outcome"]
        if outcome not in OUTCOMES:
            raise GoldError(f"{where}: expected.outcome is one of {', '.join(OUTCOMES)}")
        if not isinstance(expected["targets"], list):
            raise GoldError(f"{where}: expected.targets is a list")
        targets = tuple(_target(t, f"{where}.targets[{i}]")
                        for i, t in enumerate(expected["targets"]))
        negative = subgroup == "negative"
        if negative != (outcome != "hit"):
            raise GoldError(f"{where}: negative rows, and only they, expect no hit")
        if outcome == "hit" and not targets:
            raise GoldError(f"{where}: a hit row names at least one target")
        if negative and (targets or scope is None):
            raise GoldError(f"{where}: a negative row is scoped and names no target")
        outside_raw = raw.get("evidence_outside_scope") or []
        if not isinstance(outside_raw, list):
            raise GoldError(f"{where}: evidence_outside_scope is a list")
        outside = tuple(_target(t, f"{where}.evidence_outside_scope[{i}]")
                        for i, t in enumerate(outside_raw))
        rows.append(GoldRow(row_id, str(subgroup), query,
                            str(scope["source"]) if scope else None,
                            str(outcome), targets, outside))
    if not rows:
        raise GoldError("the gold file has no rows")
    return rows


def load_gold(path: Path) -> list[GoldRow]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise GoldError(f"cannot read gold file: {exc}") from exc
    return parse_gold(data)


# ---------------------------------------------------------------------------
# Answers and scoring (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hit:
    sha256: str
    material: str
    page: int
    pages: frozenset[int]


@dataclass(frozen=True)
class Answer:
    hits: tuple[Hit, ...]
    scope_state: str | None
    latency_ms: float
    retrieval_mode: RetrievalMode | None = None


def _names(hit: Hit, target: Target) -> bool:
    return hit.sha256 == target.sha256 and hit.material == target.material_relpath


def first_match_rank(hits: Sequence[Hit], targets: Sequence[Target], k: int) -> int | None:
    """1-based rank of the first hit retrieving a target page, within ``k``."""
    for rank, hit in enumerate(hits[:k], start=1):
        retrieved = hit.pages | {hit.page}
        if any(_names(hit, t) and retrieved & t.pages for t in targets):
            return rank
    return None


def exact_locator_at_1(hits: Sequence[Hit], targets: Sequence[Target]) -> bool:
    """The first hit names the target file and its best page is a target page."""
    return bool(hits) and any(_names(hits[0], t) and hits[0].page in t.pages
                              for t in targets)


def ndcg_at_10(hits: Sequence[Hit], targets: Sequence[Target], k: int = DEFAULT_K) -> float:
    """Binary-gain nDCG@k over target pages.

    A hit gains once, at its rank, when it retrieves a target page no earlier
    hit already credited: one hit occupies one rank even when it confirms
    several target pages. The ideal order gives every target page its own hit,
    so the score stays below one for a row whose targets share a hit.
    """
    relevant = sum(len(t.pages) for t in targets)
    if not relevant or k <= 0:
        return 0.0
    credited: set[tuple[str, str, int]] = set()
    dcg = 0.0
    for rank, hit in enumerate(hits[:k], start=1):
        gained = False
        for target in targets:
            if not _names(hit, target):
                continue
            for page in hit.pages | {hit.page}:
                key = hit.sha256, hit.material, page
                if page in target.pages and key not in credited:
                    credited.add(key)
                    gained = True
        if gained:
            dcg += 1.0 / math.log2(rank + 1)
    ideal = min(relevant, k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal + 1))
    return dcg / idcg


@dataclass(frozen=True)
class RowScore:
    id: str
    subgroup: str
    outcome: str
    rank: int | None
    locator: bool
    passed: bool
    leaked: int
    identity_mismatch: int
    latency_ms: float
    scope_state: str | None = None
    candidates_returned: int = 0
    retrieval_mode: RetrievalMode | None = None
    ndcg_at_10: float = 0.0


def score_row(row: GoldRow, answer: Answer, members: Mapping[str, frozenset[str]],
              k: int) -> RowScore:
    """Score one answer. ``members``: source_id -> its PDFs (materials-relative)."""
    allowed = members.get(row.scope_source) if row.scope_source else None
    leaked = (sum(1 for hit in answer.hits[:k] if hit.material not in allowed)
              if allowed is not None else 0)
    mismatch = sum(1 for hit in answer.hits[:k] for t in row.targets
                   if hit.sha256 == t.sha256 and hit.material != t.material_relpath)
    observed = (answer.latency_ms, answer.scope_state, len(answer.hits), answer.retrieval_mode)
    if row.outcome == "hit":
        rank = first_match_rank(answer.hits, row.targets, k)
        locator = exact_locator_at_1(answer.hits, row.targets)
        return RowScore(row.id, row.subgroup, row.outcome, rank, locator,
                        rank is not None and leaked == 0, leaked, mismatch,
                        *observed, ndcg_at_10=ndcg_at_10(answer.hits, row.targets, k))
    outside = first_match_rank(answer.hits, row.outside, k) is not None
    if row.outcome == "empty-eligible-scope":
        passed = answer.scope_state in EMPTY_SCOPE_STATES and not answer.hits
    else:
        # This control verifies eligibility and that the known outside target
        # stayed outside. It cannot judge scientific relevance of in-scope hits.
        passed = (answer.scope_state in ELIGIBLE_SCOPE_STATES and leaked == 0 and not outside)
    return RowScore(row.id, row.subgroup, row.outcome, None, False, passed, leaked,
                    mismatch, *observed)


def _percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile; 0.0 for no values."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


@dataclass(frozen=True)
class GroupMetrics:
    n: int
    recall_at_5: float
    recall_at_10: float
    mrr_at_10: float
    exact_locator_at_1: float
    ndcg_at_10: float = 0.0


def group_metrics(scores: Sequence[RowScore]) -> GroupMetrics:
    n = len(scores)
    if not n:
        return GroupMetrics(0, 0.0, 0.0, 0.0, 0.0, 0.0)
    return GroupMetrics(
        n,
        sum(1 for s in scores if s.rank is not None and s.rank <= 5) / n,
        sum(1 for s in scores if s.rank is not None and s.rank <= 10) / n,
        sum(1.0 / s.rank for s in scores if s.rank is not None and s.rank <= 10) / n,
        sum(1 for s in scores if s.locator) / n,
        sum(s.ndcg_at_10 for s in scores) / n,
    )


@dataclass
class ArmResult:
    arm: str
    overall: GroupMetrics
    subgroups: dict[str, GroupMetrics]
    negatives_n: int
    negatives_passed: int
    leaked_hits: int
    identity_mismatches: int
    p50_ms: float
    p95_ms: float
    peak_rss_mib: float
    rows: list[RowScore] = field(default_factory=list)
    cold_start_ms: float = 0.0
    retrieval_modes: list[str] = field(default_factory=list)
    meaning_share: float | None = None
    fallbacks: int = 0

    def negative_passes(self) -> set[str]:
        return {r.id for r in self.rows if r.subgroup == "negative" and r.passed}

    @property
    def fallback_rate(self) -> float:
        return self.fallbacks / len(self.rows) if self.rows else 0.0


def summarise(arm: str, scores: Sequence[RowScore], peak_rss_mib: float) -> ArmResult:
    positives = [s for s in scores if s.outcome == "hit"]
    negatives = [s for s in scores if s.outcome != "hit"]
    latencies = [s.latency_ms for s in scores]
    return ArmResult(
        arm=arm,
        overall=group_metrics(positives),
        subgroups={g: group_metrics([s for s in positives if s.subgroup == g])
                   for g in POSITIVE_SUBGROUPS},
        negatives_n=len(negatives),
        negatives_passed=sum(1 for s in negatives if s.passed),
        leaked_hits=sum(s.leaked for s in scores),
        identity_mismatches=sum(s.identity_mismatch for s in scores),
        p50_ms=_percentile(latencies, 0.50),
        p95_ms=_percentile(latencies, 0.95),
        peak_rss_mib=peak_rss_mib,
        rows=list(scores),
        retrieval_modes=sorted({s.retrieval_mode for s in scores if s.retrieval_mode is not None}),
        meaning_share=MIXED_ARMS.get(arm.removesuffix("+KG")),
        fallbacks=sum(1 for s in scores if s.retrieval_mode == "lexical-fallback"),
    )


@dataclass(frozen=True)
class Verdict:
    arm: str
    promoted: bool
    failed: tuple[str, ...]


def default_decision(results: Mapping[str, ArmResult], baseline: str = BASELINE_ARM,
                     *, k: int = DEFAULT_K) -> tuple[str, list[Verdict]]:
    """EVALUATION-PROTOCOL §2.3: a candidate replaces lexical only if it clears all.

    Recall@10 strictly above the baseline; Exact-Locator@1 on the exact subgroup
    down by less than 2 points; every scoped negative the baseline passes still
    passes, with no leaked hit; peak RSS under 2.5 GiB and P95 under 300 ms.
    Ties among promoted arms break on Recall@10, MRR@10, exact Locator@1, name.
    """
    base = results[baseline]
    base_exact = base.subgroups["exact"].exact_locator_at_1
    verdicts: list[Verdict] = []
    for name in sorted(results):
        if name == baseline:
            continue
        cand = results[name]
        failed: list[str] = []
        if name not in MIXED_ARMS:
            failed.append("diagnostic arm outside the deployable hybrid configurations")
        if k != DEFAULT_K:
            failed.append("production decision requires the protocol's top-10 window")
        if not cand.overall.recall_at_10 > base.overall.recall_at_10:
            failed.append("recall@10 does not beat lexical")
        if base_exact - cand.subgroups["exact"].exact_locator_at_1 >= MAX_EXACT_LOCATOR_DROP:
            failed.append("exact-locator@1 on the exact subgroup drops by 2 points or more")
        if not base.negative_passes() <= cand.negative_passes() or cand.leaked_hits:
            failed.append("breaks a scoped negative or leaks across scope")
        if cand.peak_rss_mib >= MAX_PEAK_RSS_MIB:
            failed.append("peak RSS is 2.5 GiB or more")
        if cand.p95_ms >= MAX_P95_MS:
            failed.append("P95 latency is 300 ms or more")
        verdicts.append(Verdict(name, not failed, tuple(failed)))
    promoted = [results[v.arm] for v in verdicts if v.promoted]
    if not promoted:
        return baseline, verdicts
    best = max(promoted, key=lambda r: (r.overall.recall_at_10, r.overall.mrr_at_10,
                                        r.subgroups["exact"].exact_locator_at_1,
                                        [-ord(c) for c in r.arm]))
    return best.arm, verdicts


# ---------------------------------------------------------------------------
# The world and its arms
# ---------------------------------------------------------------------------


@dataclass
class World:
    repo_root: Path
    repo: Repo
    members: dict[str, frozenset[str]]


def source_members(repo: Repo, source_ids: Sequence[str]) -> dict[str, frozenset[str]]:
    """Invert the shared material ownership index for the requested sources."""
    from learning_os.store.materials.search_index import material_source_index

    members: dict[str, set[str]] = {source_id: set() for source_id in source_ids}
    for path, owners in material_source_index(repo).items():
        for source_id in owners:
            if source_id in members:
                members[source_id].add(path)
    return {source_id: frozenset(paths) for source_id, paths in members.items()}


def open_world(repo_root: Path, rows: Sequence[GoldRow]) -> World:
    from learning_os.store.loading import load_repo

    repo = load_repo(repo_root)
    ids = [t.source_id for row in rows for t in (*row.targets, *row.outside)]
    ids += [row.scope_source for row in rows if row.scope_source]
    return World(repo_root, repo, source_members(repo, ids))


def check_ownership(world: World, rows: Sequence[GoldRow]) -> list[str]:
    """Every gold target's file belongs to its source in this world."""
    problems: list[str] = []
    for row in rows:
        for target in (*row.targets, *row.outside):
            if target.material_relpath not in world.members.get(target.source_id, frozenset()):
                problems.append(f"{row.id}: {target.material_relpath} is not a material of "
                                f"{target.source_id} in this world")
    return problems


def _hits_from(payload_hits: Sequence[Mapping[str, object]]) -> tuple[Hit, ...]:
    hits: list[Hit] = []
    for raw in payload_hits:
        pages = raw.get("pages") or []
        ref = raw.get("material_reference")
        if not isinstance(ref, Mapping) or not isinstance(ref.get("material"), str):
            raise RuntimeError("material.search returned a hit without a verified physical reference")
        hits.append(Hit(str(raw.get("sha256")), str(ref["material"]),
                        int(str(raw.get("page"))),
                        frozenset(int(str(p)) for p in pages if isinstance(p, int))))
    return tuple(hits)


def _arm_search(
    world: World, row: GoldRow, k: int, *, mode: RetrievalMode, meaning_share: float = MEANING_SHARE,
) -> Answer:
    started = time.perf_counter()
    result = execute_search(world.repo_root, row.query, limit=k, repo=world.repo,
                            source_id=row.scope_source, mode=mode, meaning_share=meaning_share)
    elapsed = (time.perf_counter() - started) * 1000.0
    if result.status != "ok":
        raise RuntimeError(f"{mode}: material.search is {result.status}: "
                           f"{result.reason}: {result.message}")
    if result.retrieval_mode != mode:
        raise RuntimeError(f"{mode}: received {result.retrieval_mode} "
                           f"(semantic index: {result.semantic_index_status})")
    state = result.scope.get("state") if result.scope else None
    return Answer(_hits_from(result.hits), str(state) if state else None, elapsed, result.retrieval_mode)


def arm_lexical(world: World, row: GoldRow, k: int) -> Answer:
    """Arm L: the lexical baseline, independent of the product default."""
    return _arm_search(world, row, k, mode="lexical")


def _with_graph(
    retrieve: Callable[[World, GoldRow, int], Answer], world: World, row: GoldRow, k: int,
) -> Answer:
    from learning_os.derive.concept_graph import concept_names, neighbourhood, seeds_in_text

    started = time.perf_counter()
    base = retrieve(world, row, k)
    seeds = seeds_in_text(world.repo.concepts, row.query)
    if not seeds:
        return replace(base, latency_ms=(time.perf_counter() - started) * 1000)

    graph = neighbourhood(world.repo.relations, seeds)
    hits: dict[tuple[str, str, int], Hit] = {}
    scores: dict[tuple[str, str, int], float] = {}
    base_ranks: dict[tuple[str, str, int], int] = {}

    def add(answer: Answer, weight: float, *, is_base: bool = False) -> None:
        for rank, hit in enumerate(answer.hits, 1):
            key = hit.sha256, hit.material, hit.page
            hits.setdefault(key, hit)
            scores[key] = scores.get(key, 0) + weight / (60 + rank)
            if is_base:
                base_ranks[key] = rank

    add(base, 1, is_base=True)
    for concept_id in graph.neighbour_ids()[:5]:
        labels = concept_names(world.repo.concepts, concept_id)
        if labels:
            add(retrieve(world, replace(row, query=labels[0]), k), 0.5)

    ranked = sorted(hits, key=lambda key: (-scores[key], base_ranks.get(key, 10**9), *key))
    return replace(base, hits=tuple(hits[key] for key in ranked[:k]),
                   latency_ms=(time.perf_counter() - started) * 1000)


def arm_graph(world: World, row: GoldRow, k: int) -> Answer:
    return _with_graph(arm_lexical, world, row, k)


#: Words and meaning together, by the share of the meaning in the score of a page.
MIXED_ARMS: dict[str, float] = {"H-CC30": 0.3, "H-CC50": 0.5, "H-CC70": 0.7}
ARMS: dict[str, Callable[[World, GoldRow, int], Answer]] = {
    "L": arm_lexical,
    "D": partial(_arm_search, mode="semantic"),
    "KG": arm_graph,
}
for _name, _share in MIXED_ARMS.items():
    _retrieve = partial(_arm_search, mode="hybrid", meaning_share=_share)
    ARMS[_name] = _retrieve
    ARMS[f"{_name}+KG"] = partial(_with_graph, _retrieve)


def _peak_rss_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def run_arm(arm: str, repo_root: Path, rows: Sequence[GoldRow], k: int) -> ArmResult:
    """Run one arm over every row in this process."""
    world = open_world(repo_root, rows)
    retrieve = ARMS[arm]
    warmup = replace(rows[0], query="research material", scope_source=None)
    cold_start = retrieve(world, warmup, k).latency_ms
    scores = [score_row(row, retrieve(world, row, k), world.members, k) for row in rows]
    result = summarise(arm, scores, _peak_rss_mib())
    result.cold_start_ms = cold_start
    return result


def run_benchmark(arms: Sequence[str], repo_root: Path, rows: Sequence[GoldRow], k: int,
                  *, isolate: bool = True) -> dict[str, ArmResult]:
    """Each arm in its own spawned process (honest per-arm RSS), one at a time."""
    if not isolate:
        return {arm: run_arm(arm, repo_root, rows, k) for arm in arms}
    out: dict[str, ArmResult] = {}
    for arm in arms:
        with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
            out[arm] = pool.submit(run_arm, arm, repo_root, list(rows), k).result()
    return out


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _pct(value: float) -> str:
    return f"{100 * value:.1f}"


def render_table(results: Mapping[str, ArmResult], decision: tuple[str, list[Verdict]],
                 *, k: int) -> str:
    lines = [
        "| arm | group | n | R@5 | R@10 | MRR@10 | nDCG@10 | Loc@1 | scope controls passed "
        "| leaked hits | fallback % | P50 ms | P95 ms | cold start ms | peak RSS MiB |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name in sorted(results):
        res = results[name]
        groups = [("all", res.overall), *((g, res.subgroups[g]) for g in POSITIVE_SUBGROUPS)]
        for group, m in groups:
            if group == "all":
                extra = (f"{res.negatives_passed}/{res.negatives_n} | {res.leaked_hits} | "
                         f"{_pct(res.fallback_rate)} | {res.p50_ms:.1f} | {res.p95_ms:.1f} | "
                         f"{res.cold_start_ms:.1f} | {res.peak_rss_mib:.0f}")
            else:
                extra = " | ".join([""] * 7)
            lines.append(f"| {name} | {group} | {m.n} | {_pct(m.recall_at_5)} | "
                         f"{_pct(m.recall_at_10)} | {_pct(m.mrr_at_10)} | "
                         f"{_pct(m.ndcg_at_10)} | "
                         f"{_pct(m.exact_locator_at_1)} | {extra} |")
    chosen, verdicts = decision
    lines.append("")
    lines.append(f"Scored window k={k}. Scope controls measure eligibility and outside-target exclusion only.")
    for name in sorted(results):
        result = results[name]
        modes = ", ".join(result.retrieval_modes)
        share = f", share of the meaning {result.meaning_share}" if result.meaning_share else ""
        lines.append(f"- {name} actual retrieval: {modes}{share}")
    lines.append(f"Default (EVALUATION-PROTOCOL §2.3): **{chosen}**")
    if not verdicts:
        lines.append("- no candidate arm ran; lexical stays the default")
    for v in verdicts:
        lines.append(f"- {v.arm}: " + ("clears every condition" if v.promoted
                                       else "; ".join(v.failed)))
    mismatches = sum(r.identity_mismatches for r in results.values())
    if mismatches:
        lines.append(f"- note: {mismatches} hit(s) matched a target's bytes under "
                     "another path (counted as misses: identity binds the path)")
    return "\n".join(lines)


def render_rows(results: Mapping[str, ArmResult]) -> str:
    """Per-row lines for dev tuning; never used with --aggregate-only."""
    lines = ["| arm | row | subgroup | expected | scope state | candidates | rank | loc@1 | passed | leaked | ms |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for name in sorted(results):
        for s in results[name].rows:
            lines.append(f"| {name} | {s.id} | {s.subgroup} | {s.outcome} | "
                         f"{s.scope_state or '-'} | {s.candidates_returned} | {s.rank or '-'} | "
                         f"{'y' if s.locator else ''} | {'y' if s.passed else 'n'} | "
                         f"{s.leaked} | {s.latency_ms:.1f} |")
    return "\n".join(lines)


def render_deltas(results: Mapping[str, ArmResult], *, baseline: str = BASELINE_ARM) -> str:
    """Paired per-row deltas against the baseline arm; dev tuning only."""
    if baseline not in results or len(results) < 2:
        return ""
    base_rows = {s.id: s for s in results[baseline].rows}
    lines = ["| row | subgroup | arm | nDCG@10 L | nDCG@10 arm | nDCG delta | rank L | "
             "rank arm | rank delta |",
             "|---|---|---|---|---|---|---|---|---|"]
    for name in sorted(results):
        if name == baseline:
            continue
        for score in results[name].rows:
            before = base_rows.get(score.id)
            if before is None:
                continue
            if before.rank is None and score.rank is None:
                rank_delta = "="
            elif before.rank is None:
                rank_delta = f"new at {score.rank}"
            elif score.rank is None:
                rank_delta = f"lost {before.rank}"
            else:
                rank_delta = f"{score.rank - before.rank:+d}"
            lines.append(
                f"| {score.id} | {score.subgroup} | {name} | {_pct(before.ndcg_at_10)} | "
                f"{_pct(score.ndcg_at_10)} | "
                f"{100 * (score.ndcg_at_10 - before.ndcg_at_10):+.1f} | "
                f"{before.rank or '-'} | {score.rank or '-'} | {rank_delta} |"
            )
    lines.append("")
    lines.append("nDCG delta is percentage points against the baseline arm on the same row.")
    return "\n".join(lines)


def to_json(results: Mapping[str, ArmResult], decision: tuple[str, list[Verdict]],
            *, aggregate_only: bool) -> dict[str, object]:
    arms: dict[str, object] = {}
    for name, res in results.items():
        data = asdict(res)
        if aggregate_only:
            data.pop("rows")
        arms[name] = data
    chosen, verdicts = decision
    return {"default": chosen, "verdicts": [asdict(v) for v in verdicts], "arms": arms}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score retrieval arms over a gold query set (offline; writes only --out).")
    parser.add_argument("--gold", required=True, type=Path, help="gold YAML (rows: [...])")
    parser.add_argument("--repo-root", required=True, type=Path,
                        help="the benchmark world's Core repository root")
    parser.add_argument("--arm", action="append", choices=sorted(ARMS), default=None,
                        help="arm to run (repeatable; default: every arm)")
    parser.add_argument("--k", type=int, default=DEFAULT_K, choices=range(1, 51),
                        metavar="K", help="hits scored per query (1-50, default 10)")
    parser.add_argument("--aggregate-only", action="store_true",
                        help="print only the aggregate table and the default decision")
    parser.add_argument("--no-isolate", action="store_true",
                        help="run arms in this process (peak RSS is then shared)")
    parser.add_argument("--out", type=Path, help="also write the result as JSON here")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        output = guard_tool_output_path(args.out, repo_root=args.repo_root) if args.out else None
        if output is not None and output == args.gold.resolve():
            raise GoldError("--out must be a different file from --gold")
        rows = load_gold(args.gold)
        world = open_world(args.repo_root, rows)
        problems = check_ownership(world, rows)
    except (GoldError, WriteScopeError) as exc:
        detail = "could not validate benchmark inputs or output" if args.aggregate_only else str(exc)
        print(f"retrieval_benchmark: {detail}", file=sys.stderr)
        return 2
    if problems:
        detail = (f"{len(problems)} gold target(s)" if args.aggregate_only
                  else "; ".join(problems[:10]))
        print(f"retrieval_benchmark: gold does not fit this world: {detail}", file=sys.stderr)
        return 2
    arms = args.arm or sorted(ARMS)
    if BASELINE_ARM not in arms:
        arms = [BASELINE_ARM, *arms]
    try:
        results = run_benchmark(arms, args.repo_root, rows, args.k, isolate=not args.no_isolate)
    except Exception:
        if not args.aggregate_only:
            raise
        print("retrieval_benchmark: an arm failed", file=sys.stderr)
        return 2
    decision = default_decision(results, k=args.k)
    print(render_table(results, decision, k=args.k))
    if not args.aggregate_only:
        print()
        print(render_rows(results))
        deltas = render_deltas(results)
        if deltas:
            print()
            print(deltas)
    if output is not None:
        output.write_text(json.dumps(to_json(results, decision, aggregate_only=args.aggregate_only),
                                     indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
