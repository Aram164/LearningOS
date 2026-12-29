"""Two-language merged PDF search and display naming for readable replies."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from contextlib import closing, nullcontext
from pathlib import Path
from typing import cast

from learning_os.domain.snapshot import Repo
from learning_os.domain.topic_names import cut
from learning_os.store.materials.record_sections import apply_hygiene
from learning_os.store.materials.retrieval_contract import PreparedSearchContext
from learning_os.store.materials.retrieval_state import build_completeness
from learning_os.store.materials.search_index import (
    ObservationsChanged,
    RetrievalMode,
    SearchBatch,
    execute_search,
)

LISTS = re.compile(
    r"^(subject |author |name )?(index|bibliography|references|contents?|table of contents?|glossary)$"
    r"|^(literatur|stichwort|sach|namen|personen|inhalts)(verzeichnis|register)$"
    r"|^literatur$|^register$",
    re.I,
)
DEEP = 25
#: What one place further down its own ranking costs a hit, in the units of
#: `_question_held` (a word found on 1 page in 100 is worth 4.6).
PLACE = 0.5
#: A hit after how much of its question the page holds, and whether that is all of it.
Found = tuple[tuple[float, bool], dict[str, object]]
OWN = 3


def _as_dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def book_name(
    sources: Mapping[str, object],
    material_relpath: str,
    source_ids: Sequence[str] = (),
) -> str:
    """Display name for a PDF: registered book title (with author surnames) or filename stem."""
    raw_stem = material_relpath.rsplit("/", 1)[-1].removesuffix(".pdf")
    name = re.sub(r"_[0-9a-f]{32}$", "", raw_stem)
    for sid in source_ids:
        src = sources.get(sid)
        data = getattr(src, "data", src)
        if not isinstance(data, Mapping):
            continue
        title = data.get("title")
        if not isinstance(title, str) or not title or data.get("type") != "book":
            continue
        raw_authors = data.get("authors")
        authors = (
            [a for a in raw_authors if isinstance(a, str) and a.split()]
            if isinstance(raw_authors, list)
            else []
        )
        surnames = [a.split()[-1] for a in authors]
        if len(surnames) <= 2:
            who = surnames
        else:
            who = [f"{surnames[0]} et al."]
        named = any(w.split()[0].casefold() in title.casefold() for w in who)
        label = title if named or not who else f"{'/'.join(who)}, {title}"
        return cut(label, 52)
    return cut(name, 52)


def book(repo: Repo, hit: Mapping[str, object]) -> str:
    """Display name for one search hit using ``book_name``."""
    bib = hit.get("bibliographic")
    sids = _str_list(bib.get("source_ids")) if isinstance(bib, Mapping) else []
    return book_name(repo.sources, str(hit.get("material") or ""), sids)


def own_files(repo: Repo, uid: str, files: Sequence[str]) -> list[str]:
    """Materials-relative PDFs declared as the open lecture's own slides/brief/reference."""
    unit = repo.units.get(uid)
    if unit is None:
        return []
    rows = (getattr(unit, "data", None) or {}).get("scope_sources")
    if not isinstance(rows, list):
        return []
    for kind in ("slides", "brief", "reference"):
        names: list[str] = []
        for row in rows:
            if not isinstance(row, Mapping) or row.get("authority") != kind:
                continue
            loc = str(row.get("locator") or "")
            match = re.match(r"\s*(.+?\.pdf)", loc, re.I)
            if match:
                names.append(match.group(1))
        got = [f for f in files if any(f == n or f.endswith("/" + n) for n in names)]
        if got:
            return sorted(got)
    return []


def _material_pdf_files(repo: Repo) -> list[str]:
    mat_root = repo.learningos_root / "materials"
    if not mat_root.exists():
        return []
    resolved = mat_root.resolve()
    if not resolved.is_dir():
        return []
    return sorted(p.relative_to(resolved).as_posix() for p in resolved.rglob("*.pdf"))


_QUESTION = re.compile(
    r"^(?:what (?:is|are)|how (?:does|do)|please explain|was (?:ist|sind)|"
    r"wie (?:funktioniert|funktionieren)|erkläre (?:mir )?(?:bitte )?)(?:\s+|$)", re.I,
)


def search_words(query: str) -> str:
    """Only strip question introductions. Preserve operators and conditions verbatim."""
    stripped = _QUESTION.sub("", query.strip(), count=1)
    if stripped != query.strip():
        stripped = re.sub(r"^(?:the|der|die|das)\s+", "", stripped, flags=re.I)
    return stripped if re.search(r"\w", stripped) else query


def merged(
    repo_root: Path,
    repo: Repo | None,
    words: str,
    also: str | None = None,
    uid: str | None = None,
    *,
    unit_id: str | None = None,
    module_id: str | None = None,
    source_id: str | None = None,
    material: str | None = None,
    mode: RetrievalMode | None = None,
    shared_batch: SearchBatch | None = None,
    pages_only: bool = False,
    prepared_context: PreparedSearchContext | None = None,
) -> tuple[list[dict[str, object]], int, dict[str, object], str]:
    """Search one question in up to two languages and rank all hits together.

    Own slides that hold the whole question lead (at most 3), index pages come last.
    """
    queries = list(dict.fromkeys(search_words(q) for q in (words, also) if q))
    batch = shared_batch or SearchBatch()
    text_headings: dict[tuple[str, int], bool] = {}
    unavailable: list[dict[str, object]] = []
    seen: set[tuple[object, object]] = set()
    prints: set[str] = set()
    digests: list[str] = []
    main_completeness: list[object] = []

    def run(q: str, *, mat: str | None = None) -> tuple[dict[str, object], list[Found]]:
        result = execute_search(
            repo_root,
            q,
            limit=DEEP,
            repo=repo,
            unit_id=unit_id,
            module_id=module_id,
            source_id=source_id,
            material=mat if mat is not None else material,
            mode=mode,
            batch=batch,
            pages_only=pages_only,
            prepared_context=prepared_context,
            text_headings=text_headings,
        )
        as_dict = _as_dict(result.to_dict())
        digests.append(str(as_dict.get("observations_sha256") or ""))
        if as_dict.get("status") != "ok":
            unavailable.append(as_dict)
        hits = [hit for hit in result.hits if isinstance(hit, dict)]
        if mat is None:
            main_completeness.append(as_dict.get("completeness"))
            as_dict["_documents"] = batch.documents
            as_dict["_library"] = batch.library
            as_dict["_scope_paths"] = batch.paths
        for hit in hits:
            hit["_alternatives"] = batch.alternatives.get(
                (str(hit["sha256"]), int(str(hit["page"]))), [],
            )
        return as_dict, list(zip(result.matches, hits, strict=True))

    def fresh(hit: dict[str, object]) -> bool:
        """Whether *hit* is new; mutates nothing, so rejected hits stay candidates."""
        key = (hit.get("sha256"), hit.get("page"))
        snippet = str(hit.get("snippet") or "")
        fingerprint = re.sub(r"\W+", "", snippet).casefold()[:60]
        if key in seen or (len(fingerprint) == 60 and fingerprint in prints):
            return False
        return True

    def accept(hit: dict[str, object]) -> None:
        key = (hit.get("sha256"), hit.get("page"))
        snippet = str(hit.get("snippet") or "")
        fingerprint = re.sub(r"\W+", "", snippet).casefold()[:60]
        seen.add(key)
        prints.add(fingerprint)

    def take(rankings: Sequence[Sequence[Found]], most: int) -> list[dict[str, object]]:
        """Up to *most* new hits. Every ranking keeps its order; of their next hits the one
        whose page holds more of its question goes first, and equals take turns."""
        next_up = [0] * len(rankings)
        taken: list[dict[str, object]] = []
        while len(taken) < most:
            waiting = [
                (round(PLACE * turn - rankings[lane][turn][0][0], 1), turn, lane)
                for lane, turn in enumerate(next_up)
                if turn < len(rankings[lane])
            ]
            if not waiting:
                break
            _, turn, lane = min(waiting)
            next_up[lane] += 1
            hit = rankings[lane][turn][1]
            if fresh(hit):
                accept(hit)
                taken.append(hit)
        return taken

    def is_list(hit: Mapping[str, object]) -> bool:
        section = hit.get("section")
        title = section.get("title") if isinstance(section, Mapping) else None
        return bool(LISTS.match(str(title or "").strip()))

    with (closing(batch) if shared_batch is None else nullcontext()):
        answers = [run(q) for q in queries]
        info = answers[0][0]
        if unavailable:
            return [], 0, unavailable[0], ""
        completeness_objs = [
            c for c in main_completeness if isinstance(c, Mapping)
        ]
        complete_results = (
            len(completeness_objs) == len(queries)
            and all(
                c.get("total_hits_known") is True
                and c.get("has_more") is False
                and c.get("scan_truncated") is False
                and c.get("scope") != "unavailable"
                for c in completeness_objs
            )
        )
        info["_results_complete"] = complete_results
        info["_results_scan_truncated"] = any(
            bool(c.get("scan_truncated")) for c in completeness_objs
        )
        info["_results_bounded"] = any(
            bool(c.get("has_more")) for c in completeness_objs
        )
        own: list[dict[str, object]] = []
        if uid and material is None:
            assert repo is not None
            own = take(
                [
                    [((held, whole), hit) for (held, whole), hit in run(q, mat=name)[1]
                     if whole and not is_list(hit)]
                    for name in own_files(repo, uid, _material_pdf_files(repo))
                    for q in queries
                ],
                OWN,
            )
    if unavailable:
        return [], 0, unavailable[0], ""
    rest = take([ranking for _, ranking in answers], DEEP * len(queries))
    # Shared upstream hygiene (II-2A) runs before pagination/truncation so a
    # bounded window never underfills after suppressing index/TOC pages.
    hygienic = cast("list[dict[str, object]]", list(apply_hygiene(
        repo_root, " ".join(filter(None, (words, also))), rest,
        limit=len(rest), cap=2,
        index_headings=text_headings,
    )))
    rows = (
        own
        + [h for h in hygienic if not is_list(h)]
        + [h for h in hygienic if is_list(h)]
    )
    # Lane guards alone do not describe the merged, deduplicated and
    # hygiene-ordered window. Bind its actual full-digest page identities.
    digest = hashlib.sha256(json.dumps(
        [queries, digests, uid, len(own), [(row["sha256"], row["page"]) for row in rows]],
        separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()
    return rows, len(own), info, digest


def search_text_view(
    repo_root: Path,
    repo: Repo | None,
    *,
    query: str,
    also: str | None = None,
    lecture_id: str | None = None,
    limit: int = 10,
    offset: int = 0,
    expected_observations: str | None = None,
    reply: str | None = None,
    unit_id: str | None = None,
    module_id: str | None = None,
    source_id: str | None = None,
    material: str | None = None,
    mode: RetrievalMode | None = None,
    shared_batch: SearchBatch | None = None,
    pages_only: bool = False,
    prepared_context: PreparedSearchContext | None = None,
) -> tuple[dict[str, object], str]:
    """Run two-language search and return ``(text_view, full_digest)``."""
    rows, own_count, info, digest = merged(
        repo_root,
        repo,
        query,
        also,
        lecture_id,
        unit_id=unit_id,
        module_id=module_id,
        source_id=source_id,
        material=material,
        mode=mode,
        shared_batch=shared_batch,
        pages_only=pages_only,
        prepared_context=prepared_context,
    )
    if info.get("status") != "ok":
        if expected_observations is not None or offset:
            raise ObservationsChanged("The page generation is unavailable. Restart this search.")
        return {
            "status": "unavailable",
            "reason": info.get("reason"),
            "message": info.get("message"),
            "query": query,
            "also": also,
            "rows": [],
            "completeness": build_completeness(
                status="unavailable", offset=offset, limit=limit,
                returned=0, has_more=False,
            ),
        }, ""
    if pages_only:
        digest = hashlib.sha256(f"material.search/pages-only/text/v1\n{digest}".encode()).hexdigest()
    digest16 = digest[:16]
    if expected_observations is not None and expected_observations not in (digest, digest16):
        raise ObservationsChanged(
            "material, filters or section grouping observed by this search changed; search again"
        )
    if offset > 0 and expected_observations is None:
        raise ObservationsChanged("continuation requires --expected-observations; search again")

    cov = info.get("coverage")
    cov_map = cov if isinstance(cov, Mapping) else {}
    page_rows = rows[offset : offset + limit]
    view_rows: list[dict[str, object]] = []
    sources_map: Mapping[str, object] = (
        repo.sources
        if repo is not None
        else (prepared_context.book_sources if prepared_context is not None else {})
    )
    for rank, hit in enumerate(page_rows, offset + 1):
        sec = hit.get("section")
        sec_title = sec.get("title") if isinstance(sec, Mapping) else None
        sha = str(hit.get("sha256") or "")
        page_no = hit.get("page")
        bib = hit.get("bibliographic")
        sids = _str_list(bib.get("source_ids")) if isinstance(bib, Mapping) else []
        view_rows.append(
            {
                "rank": rank,
                "alternatives": hit.get("_alternatives", []),
                "book": book_name(sources_map, str(hit.get("material") or ""), sids),
                "page": page_no,
                "section_title": str(sec_title)
                if isinstance(sec_title, str) and sec_title
                else None,
                "handle": f"{sha[:12]}:{page_no}",
                "sha256": sha,
                "machine_read": bool(hit.get("machine_read")),
                "snippet": str(hit.get("snippet") or ""),
            }
        )

    next_example = (
        f"{str(page_rows[0].get('sha256') or '')[:12]}:{page_rows[0].get('page')}"
        if page_rows
        else None
    )
    complete = bool(info.get("_results_complete"))
    scan_truncated = bool(info.get("_results_scan_truncated"))
    has_more = len(rows) > offset + limit
    if (not complete and info.get("_results_bounded")
            and offset + limit >= len(rows)):
        # The merged window stopped at its per-query depth while the source
        # still had more hits: never present that tail as the complete set.
        scan_truncated = True
    completeness = build_completeness(
        status="ok",
        offset=offset,
        limit=limit,
        returned=len(page_rows),
        has_more=has_more,
        scan_truncated=scan_truncated,
        total_hits=len(rows) if complete else None,
        total_hits_known=complete,
        coverage=cov_map if isinstance(cov_map, Mapping) else None,
        continuation_supported=True,
        exhaustive=complete,
    )
    view: dict[str, object] = {
        "snapshot_id": "",
        "reply": reply,
        "query": query,
        "also": also,
        "lecture_id": lecture_id,
        "own_count": own_count,
        "documents_indexed": cov_map.get("documents_indexed"),
        "documents_total": cov_map.get("documents_total"),
        "limit": limit,
        "offset": offset,
        "total_rows": len(rows),
        "digest16": digest16,
        "next_example": next_example,
        "rows": view_rows,
        "completeness": completeness,
        "_documents": info.get("_documents", {}),
        "_library": info.get("_library", {}),
        "_scope_paths": info.get("_scope_paths"),
    }
    return view, digest
