"""Bounded navigation projections over the shared T1 ranking."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from learning_os.derive.search.t1_ranking import RankOutcome, rank_records
from learning_os.domain.snapshot import Repo
from learning_os.domain.topic_names import cut
from learning_os.store.materials.reading_cards import ReadingStoreError

Documents = Mapping[str, tuple[str, int]]


def structured_leads(outcome: RankOutcome) -> list[dict[str, object]]:
    """Pointers only. A matching section is neither a claim nor PDF coverage."""
    return [
        {
            "id": row.id,
            "origin": row.origin,
            "version": row.version,
            "source_sha256": row.sha or None,
            "handle": row.handle or None,
            "start": row.start or None,
            "end": row.end or None,
            "section": row.section_index,
            "coverage_evidence": False,
            "review": "unreviewed" if row.origin == "private_card" else "lead",
        }
        for row in outcome.leads
    ]


def format_leads(documents: Documents, outcome: RankOutcome) -> list[str]:
    """Readable signposts from an already-computed ``RankOutcome``: every card, the best note.

    In 133 questions with a known note the second and third note were never the right one.
    """
    lines: list[str] = []
    notes = 0
    for record in outcome.leads:
        if record.origin != "private_card":
            notes += 1
            if notes == 1:
                section = f" › {cut(record.section_title, 60)}" if record.section_title else ""
                lines.append(f"{cut(record.label, 85)} · {cut(record.title, 60)}{section}")
            continue
        title_source = (
            Path(documents[record.sha][0]).stem
            if record.sha in documents else record.title
        )
        title = cut(title_source, 42)
        if record.handle and record.end >= record.start >= 1:
            lines.append(
                f"{record.display_origin} {cut(record.label, 85)} · {title}"
                f"{' › ' + cut(record.section_title, 60) if record.section_title else ''}"
                f" · only pp. {record.start}–{record.end} of {record.total_pages or '?'}"
                f" · {record.handle} · {cut(record.reasons, 75)}"
                f" · {cut(record.excerpt, 190)}"
            )
        else:
            lines.append(
                f"{record.display_origin} {cut(record.label, 85)} · {title}"
                f"{' › ' + cut(record.section_title, 60) if record.section_title else ''}"
                f" · {cut(record.reasons, 75)} · {cut(record.excerpt, 190)}"
            )
    return lines


def discover(repo: Repo, documents: Documents, query: str, *, study: bool = False,
             unit: str | None = None, source: str | None = None, scoped: bool = False,
             hybrid: bool = True, limit: int = 3, cards_only: bool = False,
             hit_pages: tuple[str, ...] = (),
             library: Documents | None = None) -> list[str]:
    """Owned T1 unified ranking (BM25F/bigram + field-split dense S2).

    Replaces the old tiny-pool lexical scorer and lexical-shortlist semantic
    comparison.  Explicit lexical-only requests skip the dense channel; private cards remain study-only and are read from the
    owner-only store with the trusted partition.
    """
    _ = hit_pages
    if not documents:
        return []

    try:
        outcome = rank_records(
            repo,
            documents,
            query,
            study=study,
            cards_only=cards_only,
            library=library,
            unit=unit,
            source=source,
            scoped=scoped,
            hybrid=hybrid,
            limit=limit,
        )
    except (OSError, ReadingStoreError):
        return ["Private cards unavailable."] if study else []
    return format_leads(documents, outcome)
