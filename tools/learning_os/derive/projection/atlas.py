"""Cross-domain atlas: every domain, its notes, shelves and excluded strata."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from learning_os.derive.projection.common import md_header as _md_header
from learning_os.domain.snapshot import Repo
from learning_os.domain.vocabulary import DOMAIN_ID_RE, RESERVED_DOMAIN_IDS
from learning_os.store.fs import iter_non_symlink_files

ATLAS_DOMAINS = [
    "mathematics", "machine-learning", "systems", "data-systems",
    "algorithms", "programming", "cross-domain",
]

#: Literal domain aliases (Option A unified vocabulary): synonymous or closely
#: related domain hints / folder buckets fold into their canonical Atlas domain
#: at the projection boundary while keeping authored records untouched and
#: preserving genuinely distinct future slugs (e.g. ``medical-imaging``).
DOMAIN_ALIASES: dict[str, str] = {
    "ml-systems": "systems",
    "software": "programming",
    "statistics": "mathematics",
}

#: Curriculum thematic-group (ADR-007) -> Atlas domain affinities. Distinct from
#: literal ``DOMAIN_ALIASES``: module ``thematic_group_ids`` contribute
#: overlapping domain-board reachability without overriding explicit concept
#: ``domain_hints`` or note ``domain_bucket``s.
THEMATIC_GROUP_DOMAINS: dict[str, tuple[str, ...]] = {
    "thematic-group-mathematics": ("mathematics",),
    "thematic-group-optimization": ("mathematics",),
    "thematic-group-machine-learning": ("machine-learning",),
    "thematic-group-ml-systems": ("systems",),
    "thematic-group-data-systems": ("data-systems",),
    "thematic-group-algorithms": ("algorithms",),
    "thematic-group-software": ("programming",),
    "thematic-group-method-admin": ("cross-domain",),
}


def resolve_domain_id(raw: object) -> str | None:
    """Validate a single-segment domain slug and apply literal alias folding."""
    if not isinstance(raw, str) or not raw or raw in RESERVED_DOMAIN_IDS:
        return None
    if not DOMAIN_ID_RE.fullmatch(raw):
        return None
    return DOMAIN_ALIASES.get(raw, raw)


def concept_topics_of(rec: Mapping[str, object]) -> list[str]:
    """Return stripped, deduplicated topic ids in authored order."""
    raw_topics = rec.get("topics")
    if not isinstance(raw_topics, Sequence) or isinstance(raw_topics, (str, bytes)):
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in raw_topics:
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
    return ordered


def resolve_topic_domains(repo: Repo) -> dict[str, tuple[str, ...]]:
    """Resolve valid topic ids via ``repo.topics -> repo.thematic_groups -> THEMATIC_GROUP_DOMAINS``."""
    resolved: dict[str, tuple[str, ...]] = {}
    for tid, topic in repo.topics.items():
        if not isinstance(topic, Mapping):
            continue
        gid = topic.get("domain")
        if not isinstance(gid, str) or gid not in repo.thematic_groups:
            continue
        doms = tuple(
            dom
            for raw_dom in THEMATIC_GROUP_DOMAINS.get(gid, ())
            if (dom := resolve_domain_id(raw_dom)) is not None
        )
        if doms:
            resolved[tid] = doms
    return resolved


def concept_topic_domains(
    rec: Mapping[str, object], topic_domains: Mapping[str, tuple[str, ...]],
) -> set[str]:
    """Resolve all topic-derived Atlas domains for one concept record."""
    return {
        dom
        for tid in concept_topics_of(rec)
        for dom in topic_domains.get(tid, ())
    }


def active_concept_domain_ids(repo: Repo) -> set[str]:
    """All valid Atlas domain ids referenced by active concepts (topics and ``domain_hints``)."""
    topic_domains = resolve_topic_domains(repo)
    domains: set[str] = set()
    for rec in repo.concepts.values():
        if rec.get("deprecated"):
            continue
        domains |= concept_topic_domains(rec, topic_domains)
        for raw in (rec.get("domain_hints") or ()):
            if (resolved := resolve_domain_id(raw)) is not None:
                domains.add(resolved)
    return domains


# Display labels for the known buckets, resolved once here and published in
# the manifest's domain catalog — interfaces read them instead of keeping
# parallel label rules (D5).
DOMAIN_LABELS = {
    "mathematics": "Mathematics", "machine-learning": "Machine learning",
    "systems": "Systems", "data-systems": "Data systems",
    "algorithms": "Algorithms", "programming": "Programming",
    "cross-domain": "Across domains",
}


def note_domain_bucket(path: Path, notes_dir: Path) -> str:
    """The ONE bucket rule (D5): the first folder under knowledge/notes/
    resolved through ``resolve_domain_id``, or 'cross-domain' for a note outside
    that tree, sitting directly under it, or carrying an invalid bucket name.
    The projection publishes each note's bucket, so consumers never re-derive
    placement from paths."""
    try:
        parts = path.relative_to(notes_dir).parts
    except ValueError:
        return "cross-domain"
    if len(parts) < 2:  # note directly under notes/ (unbucketed)
        return "cross-domain"
    return resolve_domain_id(parts[0]) or "cross-domain"


def fallback_domain_label(domain_id: str) -> str:
    """Title-cased label for a future bucket the label map does not name."""
    return " ".join(part[:1].upper() + part[1:] for part in domain_id.split("-"))


def build_domain_catalog(note_buckets, shelf_domains, concept_domains=()) -> list[dict]:
    """The ordered published domain catalog (D5): the known ATLAS_DOMAINS in
    their fixed order — empty domains included, so a consumer seeding rows
    from this catalog never drops one — then every observed valid future slug,
    sorted. Rows carry unique ids, a one-based ``order`` and a label resolved
    here once, covering notes (buckets), shelves (domains), and active concept
    domain hints. 'Not yet grouped' / 'ungrouped' stay presentation-only."""
    ids = list(ATLAS_DOMAINS)
    resolved_extras = {
        resolved
        for raw in (*note_buckets, *shelf_domains, *concept_domains)
        if (resolved := resolve_domain_id(raw)) is not None
    }
    for extra in sorted(resolved_extras):
        if extra not in ids:  # future bucket: appears, never dropped
            ids.append(extra)
    return [{"id": dom, "label": DOMAIN_LABELS.get(dom, fallback_domain_label(dom)),
             "order": index}
            for index, dom in enumerate(ids, start=1)]


ATLAS_COLLECTION_DOMAIN = {
    "math-bookshelf": "mathematics", "math-lecture-series": "mathematics",
    "ml-bookshelf": "machine-learning", "ml-lecture-series": "machine-learning",
    "ml-explainers": "machine-learning", "ml-broaden-later": "machine-learning",
    "papers-shelf": "machine-learning",
    "ml-systems-bookshelf": "systems", "ml-systems-lecture-series": "systems",
    "algorithms-bookshelf": "algorithms", "algorithms-lecture-series": "algorithms",
    "programming-bookshelf": "programming", "programming-video-courses": "programming",
    "python-internals-shelf": "programming", "project-toolbox": "programming",
    # Solved banks span mathematics, ML, algorithms and systems.
    "exam-practice-banks": "cross-domain",
}


_ATLAS_SKIP_NAMES = {".DS_Store", "INDEX.html", "README.md", "FILES.txt"}


def _atlas_short(text: str, limit: int = 220) -> str:
    """Collapse a collection description to one compact line."""
    s = " ".join(str(text).split())
    if len(s) <= limit:
        return s
    cut = s.rfind(" ", 0, limit)
    return s[: cut if cut > 0 else limit].rstrip(" ,;—-") + " …"


_ATLAS_ROLE_ORDER = {"crosswalk": 0, "reference": 1, "synthesis": 2,
                     "exercise-bank": 3, "mock-exam": 4}


def _atlas_role_order(role: str) -> tuple[int, str]:
    return (_ATLAS_ROLE_ORDER.get(role, 9), role)


def _atlas_note_link(note, repo: Repo) -> str:
    """One navigable atlas row for a note: title link, id, and state."""
    title = note.meta.get("title", note.id)
    try:
        rel = note.path.relative_to(repo.root).as_posix()
        label = f"[{title}](../{rel})"
    except ValueError:  # note outside the repo root — degrade to plain text
        label = str(title)
    state = note.meta.get("state")
    return f"{label} — `{note.id}`" + (f" · {state}" if state else "")


def _count_material_files(base: Path) -> int:
    """Files under a materials subtree (view signal only; hidden/support-skip
    names excluded). Returns 0 when the subtree does not exist."""
    if base.is_symlink() or not base.is_dir():
        return 0
    n = 0
    for f in iter_non_symlink_files(base):
        if f.name in _ATLAS_SKIP_NAMES:
            continue
        rel = f.relative_to(base)
        if any(part.startswith(".") for part in rel.parts):
            continue
        n += 1
    return n


def build_domain_atlas(repo: Repo, generated_at: str) -> str:
    """The cross-domain map (ADR-005): every domain's note coverage, curated
    shelves and wiring hubs on one page, plus the strata deliberately OUTSIDE
    retrieval — so no session's field of view collapses to the active
    workspace's domain.

    The **At a glance** block is sized to be read at every session start
    (CLAUDE.md §2); the full sections are opened on demand (CLAUDE.md §7).
    Judgments are harvested from canonical fields (collection descriptions,
    note titles) — this view authors nothing.
    """
    lines = _md_header("Domain atlas — the cross-domain map", generated_at)

    # -- gather ------------------------------------------------------------
    notes_dir = repo.root / "knowledge" / "notes"
    notes_by_domain: dict[str, list] = {}
    for n in repo.notes.values():
        notes_by_domain.setdefault(note_domain_bucket(n.path, notes_dir), []).append(n)

    shelves_by_domain: dict[str, list[tuple[str, dict, int]]] = {}
    for name in sorted(repo.collections):
        doc = repo.collections[name]
        entries = [e for e in (doc.get("entries") or []) if isinstance(e, dict)]
        dom = ATLAS_COLLECTION_DOMAIN.get(name, "cross-domain")
        shelves_by_domain.setdefault(dom, []).append((name, doc, len(entries)))

    domains = [
        entry["id"]
        for entry in build_domain_catalog(
            set(notes_by_domain), set(shelves_by_domain), active_concept_domain_ids(repo),
        )
    ]

    def role_counts(notes: list) -> dict[str, int]:
        out: dict[str, int] = {}
        for n in notes:
            r = n.meta.get("role", "synthesis")
            out[r] = out.get(r, 0) + 1
        return out

    # -- At a glance (the session-start block, CLAUDE.md §2) ---------------
    lines.append("## At a glance")
    lines.append("")
    for dom in domains:
        notes = notes_by_domain.get(dom, [])
        shelves = shelves_by_domain.get(dom, [])
        n_entries = sum(c for _, _, c in shelves)
        n_cross = sum(1 for n in notes if n.meta.get("role") == "crosswalk")
        bits = []
        noun = "note" if len(notes) == 1 else "notes"
        bits.append(f"{len(notes)} {noun}" + (f" ({n_cross} crosswalk)" if n_cross else ""))
        if shelves:
            shelf_noun = "shelf" if len(shelves) == 1 else "shelves"
            entry_noun = "entry" if n_entries == 1 else "entries"
            bits.append(f"{len(shelves)} {shelf_noun} ({n_entries} {entry_noun})")
        else:
            bits.append("no shelves yet")
        lines.append(f"- **{dom}** — " + " · ".join(bits))
    lines.append(
        "- **Outside this map (deliberate):** Foundations archive (unregistered; "
        "names in `materials/FILES.txt`) · external code repositories such as "
        "`Stratum/` (not LearningOS data) — details in the last section.")
    lines.append("")
    lines.append(
        "*Per-domain shelves and wiring hubs below · per-concept joins → "
        "`concept-index.md` · full source detail → `source-index.md` · wiring "
        "debt → `reports/health.md`.*")
    lines.append("")

    # -- full per-domain sections ------------------------------------------
    for dom in domains:
        notes = sorted(notes_by_domain.get(dom, []), key=lambda n: n.id)
        shelves = shelves_by_domain.get(dom, [])
        lines.append(f"## {dom}")
        lines.append("")
        if notes:
            rc = role_counts(notes)
            parts = " · ".join(f"{r} {rc[r]}" for r in sorted(rc))
            lines.append(f"Notes: {len(notes)} — {parts}")
        else:
            lines.append("Notes: none yet")
        cross = [n for n in notes if n.meta.get("role") == "crosswalk"]
        if cross:
            lines.append("")
            lines.append("Wiring hubs (crosswalks):")
            lines.append("")
            for n in cross:
                lines.append(f"- {_atlas_note_link(n, repo)}")
        if notes:
            # A map that only counts its territory is not a map: every note is
            # listed and linked, grouped by role, so the atlas can be navigated
            # instead of merely skimmed (ADR-005 asks for reach, not a census).
            lines.append("")
            lines.append("Notes by role:")
            lines.append("")
            by_role: dict[str, list] = {}
            for n in notes:
                by_role.setdefault(n.meta.get("role", "synthesis"), []).append(n)
            for role in sorted(by_role, key=_atlas_role_order):
                lines.append(f"- **{role}** ({len(by_role[role])})")
                for n in sorted(by_role[role], key=lambda x: str(x.meta.get("title", x.id))):
                    lines.append(f"  - {_atlas_note_link(n, repo)}")
        lines.append("")
        if shelves:
            lines.append("Shelves:")
            lines.append("")
            for name, doc, count in shelves:
                title = doc.get("title", name)
                desc = _atlas_short(doc.get("description", "")) if doc.get("description") else ""
                lines.append(f"- **[{title}](collections/{name}.md)** ({count})"
                             + (f" — {desc}" if desc else ""))
        else:
            lines.append("Shelves: none yet — sources for this domain surface only "
                         "through concept links and note references.")
        lines.append("")

    # -- deliberately excluded strata --------------------------------------
    lines.append("## Not in this map — deliberately excluded strata")
    lines.append("")
    materials = repo.learningos_root / "materials"
    if materials.is_dir():
        n_found = _count_material_files(materials / "Foundations")
        if n_found:
            lines.append(
                f"- **Foundations archive** — {n_found} files under "
                "`materials/Foundations/` (undergrad/general reference, NOT "
                "registered sources; browse only). Names are greppable in "
                "`materials/FILES.txt` (`make materials`); promotion path is "
                "WORKFLOWS §6a when one becomes relevant.")
        n_unsorted = _count_material_files(materials / "_unsorted")
        if n_unsorted:
            lines.append(
                f"- **materials/_unsorted** — {n_unsorted} files awaiting "
                "registration (WORKFLOWS §6a).")
    else:
        lines.append("- **Materials tree** — not reachable from this checkout; "
                     "archive counts unavailable.")
    lines.append(
        "- **External code repositories** — sibling worktrees such as `Stratum/` "
        "are never indexed or validated as LearningOS data; an agent may inspect "
        "them only when the current task explicitly needs code context.")
    lines.append("")
    return "\n".join(lines)
