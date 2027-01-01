"""What a readable search reply shows: book names, the learner's own slides, one row per place.

The search itself, in one language or two, is ``search_index.execute_search``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path

from learning_os.domain.snapshot import Repo
from learning_os.domain.topic_names import cut
from learning_os.store.materials.retrieval_contract import PreparedSearchContext
from learning_os.store.materials.search_index import (
    RetrievalMode,
    SearchBatch,
    execute_search,
)


def _rows(value: object) -> list[Mapping[str, object]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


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
) -> dict[str, object]:
    """What the readable reply shows of one search, in up to two languages."""
    own: list[str] = []
    if lecture_id and material is None:
        assert repo is not None
        own = own_files(repo, lecture_id, _material_pdf_files(repo))
    result = execute_search(
        repo_root,
        query,
        limit=limit,
        offset=offset,
        unit_id=unit_id,
        module_id=module_id,
        repo=repo,
        source_id=source_id,
        material=material,
        expected_observations_arg=expected_observations,
        pages_only=pages_only,
        also=also,
        own_paths=own,
        mode=mode,
        batch=shared_batch,
        prepared_context=prepared_context,
    )
    if result.status != "ok":
        return {
            "status": "unavailable",
            "reason": result.reason,
            "message": result.message,
            "query": query,
            "also": also,
            "rows": [],
            "completeness": result.completeness,
        }
    sources: Mapping[str, object] = (
        repo.sources
        if repo is not None
        else (prepared_context.book_sources if prepared_context is not None else {})
    )
    rows: list[dict[str, object]] = []
    for hit, others in zip(result.hits, result.others, strict=True):
        section = hit.get("section")
        title = section.get("title") if isinstance(section, Mapping) else None
        identity = hit.get("bibliographic")
        owners = _str_list(identity.get("source_ids")) if isinstance(identity, Mapping) else []
        sha = str(hit["sha256"])
        rows.append(
            {
                "rank": hit["rank"],
                "others": others,
                "book": book_name(sources, str(hit.get("material") or ""), owners),
                "page": hit["page"],
                "section_title": title if isinstance(title, str) and title else None,
                "handle": f"{sha[:12]}:{hit['page']}",
                "sha256": sha,
                "machine_read": bool(hit.get("machine_read")),
                "snippet": str(hit.get("snippet") or ""),
            }
        )
    coverage = result.coverage or {}
    return {
        "snapshot_id": "",
        "reply": reply,
        "query": query,
        "also": also,
        "lecture_id": lecture_id,
        "own_count": result.own_count,
        "documents_indexed": coverage.get("documents_indexed"),
        "documents_total": coverage.get("documents_total"),
        "documents_searched": result.documents_searched,
        "not_searched": [
            str(row.get("material"))
            for row in _rows(coverage.get("unindexed_route_materials"))
        ],
        "scope": result.scope,
        "words": asdict(result.words) if result.words is not None else None,
        "refresh_due": (result.freshness or {}).get("matches_text_cache") is False,
        "meaning": result.semantic_index_status,
        "words_only": result.retrieval_mode == "lexical-fallback",
        "digest16": (result.observations_sha256 or "").removeprefix("sha256:")[:16],
        "rows": rows,
        "completeness": result.completeness,
    }
