"""Learner-facing change impact preview and reverse dependency queries (H6).

Translates canonical repository changes from raw file lists into what actually
changes for the learner — lecture answers, topic answers, practice lists,
study maps, explanations quoting affected pages/materials, and lineage claims —
and answers the reverse question: "what rests on this page, file, source,
route, or concept?"

Layer discipline (ADR-018): this module lives in ``derive/semantics`` and never
imports ``app/``. Callers in ``app/`` or CLIs may pass the exact text renderers
(``render_topic``, ``render_lecture``, ``render_practice_topic``,
``render_practice_lecture``); when omitted, canonical JSON comparison over the
shared ``derive/surroundings`` view dicts is used.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlparse

from learning_os.derive.semantics.lineage import (
    LEDGER_RELATIVE,
    ClaimLineage,
    LineageError,
    load_ledger,
)
from learning_os.derive.surroundings import (
    Surroundings,
    banks_of,
    build_surroundings,
    lecture_view,
    linked_points,
    practice_lecture_view,
    practice_view,
    topic_view,
)
from learning_os.domain.curriculum.stages import stage_node
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.state_diff import diff_states, state_from_repo
from learning_os.domain.topic_names import names_topic
from learning_os.store.loading.yamlio import LoaderError, load_yaml
from learning_os.store.materials.resolution import (
    MATERIAL_RESOURCE_SUFFIXES,
    MATERIAL_SCHEME,
    material_location,
    material_uri_authority,
)
from learning_os.store.materials.slices import (
    merge_page_ranges,
    parse_locator_page_ranges,
    route_material_files,
)

ViewRenderer = Callable[[dict[str, object]], str]

_OBSIDIAN_MAT_RE = re.compile(
    r"obsidian://learningos-material\?[^\s)\]}>\"'`]+", re.IGNORECASE
)
_MATERIAL_URI_RE = re.compile(r"material://[^\s)\]}>\"'`]+")
_BARE_PAGE_SPEC_RE = re.compile(r"^\s*(\d+)(?:\s*[-\u2013]\s*(\d+))?\s*$")
_HEX_RE = re.compile(r"^[0-9a-f]{12,64}$", re.IGNORECASE)


def _str_list(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, str)]


def _canonical_json(view: dict[str, object]) -> str:
    return json.dumps(view, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def parse_page_filter(spec: str | None) -> tuple[tuple[int, int], ...]:
    """Parse flexible page specs (``"5"``, ``"5-8, 12"``, ``"pdf pp. 5-8"``) into merged ranges."""
    if not spec or not spec.strip():
        return ()
    cleaned = spec.strip()
    from_locator = parse_locator_page_ranges(cleaned)
    if from_locator:
        return tuple(merge_page_ranges(from_locator))
    ranges: list[tuple[int, int]] = []
    for part in re.split(r"\s*(?:,|\band\b)\s*", cleaned, flags=re.IGNORECASE):
        part = part.strip()
        if not part:
            continue
        match = _BARE_PAGE_SPEC_RE.fullmatch(part)
        if match is None:
            raise ValueError(f"invalid page specification: {spec!r}")
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start < 1 or start > end:
            raise ValueError(f"invalid page range {start}-{end} in {spec!r}")
        ranges.append((start, end))
    if not ranges:
        raise ValueError(f"invalid page specification: {spec!r}")
    return tuple(merge_page_ranges(ranges))


def _ranges_overlap(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
) -> bool:
    for a1, a2 in left:
        for b1, b2 in right:
            if a1 <= b2 and b1 <= a2:
                return True
    return False


def _format_ranges(ranges: Sequence[tuple[int, int]]) -> str:
    return ", ".join(f"{a}–{b}" if a != b else str(a) for a, b in ranges)


def _materials_rel_from_uri(repo: Repo, uri: object) -> str | None:
    if not isinstance(uri, str) or not uri.startswith(MATERIAL_SCHEME):
        return None
    loc = material_location(repo, uri)
    mpath = loc.get("material_path")
    if not isinstance(mpath, str) or not mpath.startswith("materials/"):
        return None
    rel = mpath[len("materials/"):]
    if PurePosixPath(rel).suffix.lower() not in MATERIAL_RESOURCE_SUFFIXES:
        return None
    return rel


def _extract_obsidian_material_links(note_body: str) -> list[tuple[str, int | None]]:
    """Extract ``(sha256_lower, page_or_none)`` pairs from obsidian material links."""
    out: list[tuple[str, int | None]] = []
    for raw in _OBSIDIAN_MAT_RE.findall(note_body):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        sha_vals = qs.get("sha256")
        if not sha_vals:
            continue
        sha = sha_vals[0].strip().lower()
        if not sha:
            continue
        page: int | None = None
        page_vals = qs.get("page")
        if page_vals:
            try:
                p_int = int(page_vals[0])
                if p_int >= 1:
                    page = p_int
            except ValueError:
                page = None
        out.append((sha, page))
    return out


def _note_material_citations(
    repo: Repo,
    note: Note,
    sha_to_rels: Mapping[str, frozenset[str]],
) -> tuple[dict[str, list[tuple[int, int]]], set[str], list[tuple[int, int]]]:
    """Return ``(rel -> page_ranges, cited_source_ids, body_page_ranges)`` for one note.

    An empty list for ``rel`` means the note cites that material file as a whole
    (no explicit page range attached to that specific citation).
    """
    file_ranges: dict[str, list[tuple[int, int]]] = {}
    cited_sources: set[str] = set(_str_list(note.meta.get("sources")))
    body_pages = parse_locator_page_ranges(note.body)

    def _add_file(rel: str, rngs: Sequence[tuple[int, int]]) -> None:
        slot = file_ranges.setdefault(rel, [])
        slot.extend(rngs)

    # 1. Durable material_analysis frontmatter binding
    ma = note.meta.get("material_analysis")
    if isinstance(ma, Mapping):
        sid = ma.get("source_id")
        if isinstance(sid, str) and sid:
            cited_sources.add(sid)
        mat = ma.get("material")
        inspected = ma.get("inspected_range")
        ma_ranges: list[tuple[int, int]] = []
        if isinstance(inspected, Mapping):
            st, en = inspected.get("start"), inspected.get("end")
            if isinstance(st, int) and isinstance(en, int) and not isinstance(st, bool) and not isinstance(en, bool) and 1 <= st <= en:
                ma_ranges.append((st, en))
        if isinstance(mat, str) and mat:
            _add_file(mat, ma_ranges)
        for digest_key in ("recorded_source_digest", "live_source_digest"):
            dig = ma.get(digest_key)
            if isinstance(dig, str) and dig:
                for rel in sha_to_rels.get(dig.removeprefix("sha256:").lower(), ()):
                    _add_file(rel, ma_ranges)

    # 2. Explicit obsidian://learningos-material?sha256=...&page=P links in body
    for sha, page in _extract_obsidian_material_links(note.body):
        page_rng: list[tuple[int, int]] = [(page, page)] if page is not None else []
        for rel in sha_to_rels.get(sha, ()):
            _add_file(rel, page_rng)

    # 3. Explicit material:// URIs in body
    for uri in _MATERIAL_URI_RE.findall(note.body):
        cleaned_uri = uri.rstrip(".,;:")
        rel_u = _materials_rel_from_uri(repo, cleaned_uri)
        if rel_u is not None:
            _add_file(rel_u, body_pages)
        auth = material_uri_authority(cleaned_uri)
        if auth is not None and auth in repo.sources:
            cited_sources.add(auth)

    return file_ranges, cited_sources, body_pages


@dataclass(frozen=True)
class _MaterialIndex:
    """Fast read-only mapping between materials-relative paths, SHA-256 digests, and sources."""

    rel_to_shas: dict[str, frozenset[str]]
    sha_to_rels: dict[str, frozenset[str]]
    source_to_rels: dict[str, frozenset[str]]
    rel_to_sources: dict[str, frozenset[str]]


def _build_material_index(repo: Repo, s: Surroundings) -> _MaterialIndex:
    rel_shas: dict[str, set[str]] = {}
    sha_rels: dict[str, set[str]] = {}
    src_rels: dict[str, set[str]] = {}
    rel_srcs: dict[str, set[str]] = {}

    def _link_sha(rel: str, sha: str) -> None:
        clean_sha = sha.removeprefix("sha256:").strip().lower()
        if not rel or not clean_sha:
            return
        rel_shas.setdefault(rel, set()).add(clean_sha)
        sha_rels.setdefault(clean_sha, set()).add(rel)

    def _link_src(sid: str, rel: str) -> None:
        if not sid or not rel:
            return
        src_rels.setdefault(sid, set()).add(rel)
        rel_srcs.setdefault(rel, set()).add(sid)

    # 1. records/materials-manifest.yaml (fast index of all 1,543 managed files + SHA-256)
    manifest_path = repo.root / "records" / "materials-manifest.yaml"
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            raw_mm = load_yaml(manifest_path, repo.root)
            files_map = raw_mm.get("files") if isinstance(raw_mm, Mapping) else None
            if isinstance(files_map, Mapping):
                for rel_k, meta in files_map.items():
                    if isinstance(rel_k, str) and isinstance(meta, Mapping):
                        sha_v = meta.get("sha256")
                        if isinstance(sha_v, str) and sha_v:
                            _link_sha(rel_k, sha_v)
        except (LoaderError, OSError):
            pass

    # 2. Source registry held materials
    for sid, sdata in repo.sources.items():
        if not isinstance(sdata, Mapping):
            continue
        rel = _materials_rel_from_uri(repo, sdata.get("material"))
        if rel is not None:
            _link_src(sid, rel)

    # 3. Route material files (links every routed file to its owning source_id)
    for route in s.places.values():
        sid_raw = route.get("source_id")
        sid = sid_raw if isinstance(sid_raw, str) else ""
        for rel in route_material_files(repo, sid, route):
            if sid:
                _link_src(sid, rel)

    # 4. Evidence records in concepts and relations (material_relpath + file_sha256 + source_id)
    for cdata in repo.concepts.values():
        for ev in cdata.get("description_evidence") or ():
            if not isinstance(ev, Mapping):
                continue
            rel_ev = ev.get("material_relpath")
            sha_ev = ev.get("file_sha256")
            sid_ev = ev.get("source_id")
            if isinstance(rel_ev, str) and rel_ev:
                if isinstance(sha_ev, str) and sha_ev:
                    _link_sha(rel_ev, sha_ev)
                if isinstance(sid_ev, str) and sid_ev:
                    _link_src(sid_ev, rel_ev)

    for rdata in repo.relations:
        for ev in rdata.get("evidence") or ():
            if not isinstance(ev, Mapping):
                continue
            rel_ev = ev.get("material_relpath")
            sha_ev = ev.get("file_sha256")
            sid_ev = ev.get("source_id")
            if isinstance(rel_ev, str) and rel_ev:
                if isinstance(sha_ev, str) and sha_ev:
                    _link_sha(rel_ev, sha_ev)
                if isinstance(sid_ev, str) and sid_ev:
                    _link_src(sid_ev, rel_ev)

    # 5. Notes material_analysis bindings
    for note in repo.notes.values():
        ma = note.meta.get("material_analysis")
        if not isinstance(ma, Mapping):
            continue
        rel_ma = ma.get("material")
        sid_ma = ma.get("source_id")
        if isinstance(rel_ma, str) and rel_ma:
            if isinstance(sid_ma, str) and sid_ma:
                _link_src(sid_ma, rel_ma)
            for key in ("recorded_source_digest", "live_source_digest"):
                dig = ma.get(key)
                if isinstance(dig, str) and dig:
                    _link_sha(rel_ma, dig)

    return _MaterialIndex(
        rel_to_shas={k: frozenset(v) for k, v in rel_shas.items()},
        sha_to_rels={k: frozenset(v) for k, v in sha_rels.items()},
        source_to_rels={k: frozenset(v) for k, v in src_rels.items()},
        rel_to_sources={k: frozenset(v) for k, v in rel_srcs.items()},
    )


def _safe_load_ledger(
    root: Path,
    ledger: Mapping[str, ClaimLineage] | None,
) -> Mapping[str, ClaimLineage]:
    if ledger is not None:
        return ledger
    if not (root / LEDGER_RELATIVE).is_file():
        return {}
    try:
        return load_ledger(root)
    except (LineageError, OSError):
        return {}


def _stage_route_ids(stage: Mapping[str, object]) -> list[str]:
    out: list[str] = []
    resources = stage.get("resources")
    for res in resources if isinstance(resources, list) else ():
        if not isinstance(res, Mapping):
            continue
        rid = res.get("route_id")
        if rid is None and isinstance(res.get("material_ref"), Mapping):
            rid = res["material_ref"].get("route_id")
        if isinstance(rid, str) and rid:
            out.append(rid)
    return out


def _build_reverse_indices(
    s: Surroundings,
) -> tuple[
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    """Build exact reverse maps for sound candidate topic discovery.

    Returns ``(unit_to_concepts, node_to_concepts, route_to_step_concepts, bank_to_units)``.
    """
    unit_to_concepts: dict[str, set[str]] = {}
    node_to_concepts: dict[str, set[str]] = {}
    route_to_step_concepts: dict[str, set[str]] = {}
    bank_to_units: dict[str, set[str]] = {}

    for uid, unit in s.units.items():
        u_set = unit_to_concepts.setdefault(uid, set())
        for node in s.points.get(uid, ()):
            nid = str(node.get("id") or "")
            cids = _str_list(node.get("concept_ids"))
            u_set.update(cids)
            if nid:
                node_to_concepts.setdefault(nid, set()).update(cids)
        for stage in s.steps.get(uid, ()):
            scids = _str_list(stage.get("concepts"))
            u_set.update(scids)
            hit = stage_node(stage, unit)
            if hit is not None:
                hid = str(hit.get("id") or "")
                if hid:
                    node_to_concepts.setdefault(hid, set()).update(scids)
            for rid in _stage_route_ids(stage):
                route_to_step_concepts.setdefault(rid, set()).update(scids)
        for bid in banks_of(s, uid):
            bank_to_units.setdefault(bid, set()).add(uid)

    return unit_to_concepts, node_to_concepts, route_to_step_concepts, bank_to_units


def _sound_candidate_topics(
    before_repo: Repo,
    after_repo: Repo,
    s_before: Surroundings,
    s_after: Surroundings,
) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
    """Compute a mathematically sound superset of concepts whose topic/practice replies can change.

    Returns ``(candidate_topics, changed_concepts, changed_units, changed_routes, changed_notes)``.
    Any concept outside ``candidate_topics`` has byte-identical inputs to both
    ``topic_view`` and ``practice_view``.
    """
    u2c_b, n2c_b, r2sc_b, b2u_b = _build_reverse_indices(s_before)
    u2c_a, n2c_a, r2sc_a, b2u_a = _build_reverse_indices(s_after)

    candidates: set[str] = set()

    # 1. Concept additions, removals, edits (+ relation neighbors!)
    all_concepts = set(s_before.concepts) | set(s_after.concepts)
    changed_concepts = {
        cid for cid in all_concepts if s_before.concepts.get(cid) != s_after.concepts.get(cid)
    }
    candidates.update(changed_concepts)

    # Relation adjacency across both before and after
    rel_neighbors: dict[str, set[str]] = {}
    for repo in (before_repo, after_repo):
        for rel in repo.relations:
            f_id, t_id = rel.get("from"), rel.get("to")
            if isinstance(f_id, str) and isinstance(t_id, str):
                rel_neighbors.setdefault(f_id, set()).add(t_id)
                rel_neighbors.setdefault(t_id, set()).add(f_id)

    for cid in changed_concepts:
        candidates.update(rel_neighbors.get(cid, ()))

    # 2. Relation additions, removals, edits
    def _rel_sig(rel: Mapping[str, object]) -> str:
        return json.dumps(dict(rel), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)

    b_rel_sigs = {_rel_sig(r): r for r in before_repo.relations}
    a_rel_sigs = {_rel_sig(r): r for r in after_repo.relations}
    for sig in set(b_rel_sigs) ^ set(a_rel_sigs):
        rel = b_rel_sigs.get(sig) or a_rel_sigs[sig]
        for end in (rel.get("from"), rel.get("to")):
            if isinstance(end, str):
                candidates.add(end)

    # 3. Unit changes & prepare-set changes
    all_units = set(s_before.units) | set(s_after.units)
    changed_units = {
        uid for uid in all_units if s_before.units.get(uid) != s_after.units.get(uid)
    }
    prepare_flipped = s_before.prepare ^ s_after.prepare
    for uid in changed_units | prepare_flipped:
        candidates.update(u2c_b.get(uid, ()))
        candidates.update(u2c_a.get(uid, ()))

    # 4. Study-map stage changes
    all_step_units = set(s_before.steps) | set(s_after.steps)
    for uid in all_step_units:
        if s_before.steps.get(uid) != s_after.steps.get(uid):
            changed_units.add(uid)
            candidates.update(u2c_b.get(uid, ()))
            candidates.update(u2c_a.get(uid, ()))

    # 5. Route/place changes (module_source_maps)
    all_routes = set(s_before.places) | set(s_after.places)
    changed_routes = {
        rid for rid in all_routes if s_before.places.get(rid) != s_after.places.get(rid)
    }
    if changed_routes:
        # Collect texts of ONLY changed routes to match against topic patterns
        changed_route_texts: list[tuple[str, bool]] = []
        for rid in changed_routes:
            candidates.update(r2sc_b.get(rid, ()))
            candidates.update(r2sc_a.get(rid, ()))
            for s_cur, n2c in ((s_before, n2c_b), (s_after, n2c_a)):
                r_obj = s_cur.places.get(rid)
                if r_obj is None:
                    continue
                for node_id in _str_list(r_obj.get("covers")):
                    candidates.update(n2c.get(node_id, ()))
                txt = s_cur.place_text.get(rid)
                if txt:
                    changed_route_texts.append((txt, s_cur is s_before))
        # Pattern match across active concepts on ONLY the changed routes (taught=True is a sound superset)
        for text, is_before in changed_route_texts:
            idx = s_before.index if is_before else s_after.index
            for cid, pats in idx.patterns.items():
                if cid in candidates:
                    continue
                if names_topic(pats, text, taught=True):
                    candidates.add(cid)

    # 6. Note changes (including exercise banks & mock exams)
    all_notes = set(before_repo.notes) | set(after_repo.notes)
    changed_notes: set[str] = set()
    for nid in all_notes:
        nb = before_repo.notes.get(nid)
        na = after_repo.notes.get(nid)
        if nb is None or na is None or nb.meta != na.meta or nb.body != na.body:
            changed_notes.add(nid)

    for nid in changed_notes:
        for repo_cur, s_cur, b2u, u2c in (
            (before_repo, s_before, b2u_b, u2c_b),
            (after_repo, s_after, b2u_a, u2c_a),
        ):
            note = repo_cur.notes.get(nid)
            if note is None:
                continue
            candidates.update(_str_list(note.meta.get("concepts")))
            if nid in s_cur.tasks:
                for uid in b2u.get(nid, ()):
                    candidates.update(u2c.get(uid, ()))
                _, items = s_cur.tasks[nid]
                for item in items:
                    for cid, pats in s_cur.index.patterns.items():
                        if cid in candidates:
                            continue
                        if names_topic(pats, item.prompt, taught=True):
                            candidates.add(cid)

    candidates &= all_concepts
    return candidates, changed_concepts, changed_units, changed_routes, changed_notes


@dataclass(frozen=True)
class AffectedReply:
    """One affected learner-facing reply (lecture, topic, or practice list)."""

    kind: str  # "lecture" | "topic" | "practice_topic" | "practice_lecture"
    id: str
    title: str
    status: str  # "added" | "removed" | "changed"


@dataclass(frozen=True)
class AffectedStudyMap:
    """One affected study map (edited directly or referencing changed items)."""

    study_map_id: str
    unit_id: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class AffectedNote:
    """One affected explanation or note (edited, quoting a changed page, or about a changed topic)."""

    note_id: str
    title: str
    role: str
    category: str  # "edited" | "quotes_changed_page" | "about_changed_topic"
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class AffectedClaim:
    """One semantic lineage claim impacted by the change."""

    claim_id: str
    claim_kind: str
    status: str
    reason: str


@dataclass(frozen=True)
class ChangeImpactReport:
    """Complete learner-facing impact report for a repository change."""

    summary: str
    changed_record_count: int
    lecture_answers: tuple[AffectedReply, ...] = ()
    topic_answers: tuple[AffectedReply, ...] = ()
    practice_topic_answers: tuple[AffectedReply, ...] = ()
    practice_lecture_answers: tuple[AffectedReply, ...] = ()
    study_maps: tuple[AffectedStudyMap, ...] = ()
    explanations_quoting_changed_pages: tuple[AffectedNote, ...] = ()
    edited_notes: tuple[AffectedNote, ...] = ()
    notes_about_changed_topics: tuple[AffectedNote, ...] = ()
    lineage_claims: tuple[AffectedClaim, ...] = ()
    candidate_topics_checked: int = 0
    total_topics: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "changed_record_count": self.changed_record_count,
            "counts": {
                "lecture_answers": len(self.lecture_answers),
                "topic_answers": len(self.topic_answers),
                "practice_topic_answers": len(self.practice_topic_answers),
                "practice_lecture_answers": len(self.practice_lecture_answers),
                "study_maps": len(self.study_maps),
                "explanations_quoting_changed_pages": len(self.explanations_quoting_changed_pages),
                "edited_notes": len(self.edited_notes),
                "notes_about_changed_topics": len(self.notes_about_changed_topics),
                "lineage_claims": len(self.lineage_claims),
            },
            "lecture_answers": [
                {"id": x.id, "title": x.title, "status": x.status}
                for x in self.lecture_answers
            ],
            "topic_answers": [
                {"id": x.id, "title": x.title, "status": x.status}
                for x in self.topic_answers
            ],
            "practice_topic_answers": [
                {"id": x.id, "title": x.title, "status": x.status}
                for x in self.practice_topic_answers
            ],
            "practice_lecture_answers": [
                {"id": x.id, "title": x.title, "status": x.status}
                for x in self.practice_lecture_answers
            ],
            "study_maps": [
                {"id": x.study_map_id, "unit_id": x.unit_id, "reasons": list(x.reasons)}
                for x in self.study_maps
            ],
            "explanations_quoting_changed_pages": [
                {"id": x.note_id, "title": x.title, "role": x.role, "reasons": list(x.reasons)}
                for x in self.explanations_quoting_changed_pages
            ],
            "edited_notes": [
                {"id": x.note_id, "title": x.title, "role": x.role, "reasons": list(x.reasons)}
                for x in self.edited_notes
            ],
            "notes_about_changed_topics": [
                {"id": x.note_id, "title": x.title, "role": x.role, "reasons": list(x.reasons)}
                for x in self.notes_about_changed_topics
            ],
            "lineage_claims": [
                {
                    "claim_id": x.claim_id,
                    "claim_kind": x.claim_kind,
                    "status": x.status,
                    "reason": x.reason,
                }
                for x in self.lineage_claims
            ],
            "perf_meta": {
                "candidate_topics_checked": self.candidate_topics_checked,
                "total_topics": self.total_topics,
            },
        }


def analyze_change_impact(
    before_repo: Repo,
    after_repo: Repo,
    *,
    ledger: Mapping[str, ClaimLineage] | None = None,
    topic_renderer: ViewRenderer | None = None,
    lecture_renderer: ViewRenderer | None = None,
    practice_topic_renderer: ViewRenderer | None = None,
    practice_lecture_renderer: ViewRenderer | None = None,
) -> ChangeImpactReport:
    """Compute exact learner-facing impact between ``before_repo`` and ``after_repo``."""
    s_before = build_surroundings(before_repo)
    s_after = build_surroundings(after_repo)

    # Record-level diff from H1 for exact changed record counts & direct changes
    patch = diff_states(state_from_repo(before_repo), state_from_repo(after_repo))
    changed_record_count = sum(len(entries) for entries in patch.values())

    r_topic = topic_renderer or _canonical_json
    r_lecture = lecture_renderer or _canonical_json
    r_pr_topic = practice_topic_renderer or _canonical_json
    r_pr_lecture = practice_lecture_renderer or _canonical_json

    # 1. Exact lecture & practice-lecture replies (all ~97 units render in ~15 ms!)
    lecture_answers: list[AffectedReply] = []
    practice_lecture_answers: list[AffectedReply] = []
    for uid in sorted(set(s_before.units) | set(s_after.units)):
        in_b = uid in s_before.units
        in_a = uid in s_after.units
        title = str((s_after.units.get(uid) or s_before.units[uid]).get("title") or uid)
        if not in_b:
            lecture_answers.append(AffectedReply("lecture", uid, title, "added"))
            practice_lecture_answers.append(AffectedReply("practice_lecture", uid, title, "added"))
            continue
        if not in_a:
            lecture_answers.append(AffectedReply("lecture", uid, title, "removed"))
            practice_lecture_answers.append(AffectedReply("practice_lecture", uid, title, "removed"))
            continue
        if r_lecture(lecture_view(s_before, uid)) != r_lecture(lecture_view(s_after, uid)):
            lecture_answers.append(AffectedReply("lecture", uid, title, "changed"))
        if r_pr_lecture(practice_lecture_view(s_before, uid)) != r_pr_lecture(
            practice_lecture_view(s_after, uid)
        ):
            practice_lecture_answers.append(AffectedReply("practice_lecture", uid, title, "changed"))

    # 2. Sound candidate superset + exact verification for topic & practice-topic replies
    candidates, changed_concepts, changed_units, changed_routes, changed_notes = (
        _sound_candidate_topics(before_repo, after_repo, s_before, s_after)
    )

    topic_answers: list[AffectedReply] = []
    practice_topic_answers: list[AffectedReply] = []
    for cid in sorted(candidates):
        in_b = cid in s_before.concepts
        in_a = cid in s_after.concepts
        label = str((s_after.concepts.get(cid) or s_before.concepts[cid]).get("label") or cid)
        if not in_b:
            topic_answers.append(AffectedReply("topic", cid, label, "added"))
            practice_topic_answers.append(AffectedReply("practice_topic", cid, label, "added"))
            continue
        if not in_a:
            topic_answers.append(AffectedReply("topic", cid, label, "removed"))
            practice_topic_answers.append(AffectedReply("practice_topic", cid, label, "removed"))
            continue
        if r_topic(topic_view(s_before, cid)) != r_topic(topic_view(s_after, cid)):
            topic_answers.append(AffectedReply("topic", cid, label, "changed"))
        if r_pr_topic(practice_view(s_before, cid)) != r_pr_topic(practice_view(s_after, cid)):
            practice_topic_answers.append(AffectedReply("practice_topic", cid, label, "changed"))

    # 3. Changed sources & changed (material_file -> page_ranges) from changed routes/sources/evidence
    changed_sources = {
        sid
        for sid in (set(before_repo.sources) | set(after_repo.sources))
        if before_repo.sources.get(sid) != after_repo.sources.get(sid)
    }
    changed_material_pages: dict[str, set[tuple[int, int]]] = {}
    changed_material_whole: set[str] = set()

    def _record_mat_pages(rel: str, rngs: Sequence[tuple[int, int]]) -> None:
        if rngs:
            changed_material_pages.setdefault(rel, set()).update(rngs)
        else:
            changed_material_whole.add(rel)

    for rid in changed_routes:
        for repo_cur, s_cur in ((before_repo, s_before), (after_repo, s_after)):
            r_obj = s_cur.places.get(rid)
            if r_obj is None:
                continue
            sid_r = r_obj.get("source_id")
            sid_str = sid_r if isinstance(sid_r, str) else ""
            loc = str(r_obj.get("locator") or "")
            rngs = parse_locator_page_ranges(loc)
            for rel in route_material_files(repo_cur, sid_str, r_obj):
                _record_mat_pages(rel, rngs)

    for sid in changed_sources:
        for repo_cur in (before_repo, after_repo):
            sdata = repo_cur.sources.get(sid)
            if isinstance(sdata, Mapping):
                rel_src = _materials_rel_from_uri(repo_cur, sdata.get("material"))
                if rel_src is not None:
                    changed_material_whole.add(rel_src)

    # Also collect page/material evidence edits in changed concepts and relations
    for cid in changed_concepts:
        for repo_cur in (before_repo, after_repo):
            cdata = repo_cur.concepts.get(cid)
            if not isinstance(cdata, Mapping):
                continue
            for ev in cdata.get("description_evidence") or ():
                if not isinstance(ev, Mapping):
                    continue
                rel_ev = ev.get("material_relpath")
                pg = ev.get("page")
                if isinstance(rel_ev, str) and rel_ev:
                    _record_mat_pages(
                        rel_ev, [(pg, pg)] if isinstance(pg, int) and pg >= 1 else ()
                    )

    # 4. Affected study maps (direct edits + references to changed routes/sources/notes/concepts)
    direct_sm_ids = set(patch.get("study_maps", ()))
    changed_note_rels: set[str] = set()
    for nid in changed_notes:
        for repo_cur in (before_repo, after_repo):
            n_obj = repo_cur.notes.get(nid)
            if n_obj is not None:
                try:
                    changed_note_rels.add(n_obj.path.relative_to(repo_cur.root).as_posix())
                except ValueError:
                    pass

    study_maps_out: list[AffectedStudyMap] = []
    all_sm_ids = sorted(set(before_repo.study_maps) | set(after_repo.study_maps))
    for smid in all_sm_ids:
        reasons: list[str] = []
        if smid in direct_sm_ids:
            reasons.append("study map edited directly")
        sm_obj = after_repo.study_maps.get(smid) or before_repo.study_maps[smid]
        uid = str(sm_obj.data.get("unit_id") or "")
        ref_routes: set[str] = set()
        ref_sources: set[str] = set()
        ref_notes: set[str] = set()
        ref_concepts: set[str] = set()
        for stage in sm_obj.data.get("stages") or ():
            if not isinstance(stage, Mapping):
                continue
            wn = stage.get("working_note")
            if isinstance(wn, str) and wn in changed_notes:
                ref_notes.add(wn)
            for c in _str_list(stage.get("concepts")):
                if c in changed_concepts:
                    ref_concepts.add(c)
            for rid in _stage_route_ids(stage):
                if rid in changed_routes:
                    ref_routes.add(rid)
            for res in stage.get("resources") or ():
                if not isinstance(res, Mapping):
                    continue
                sid_res = res.get("source_id")
                if isinstance(sid_res, str) and sid_res in changed_sources:
                    ref_sources.add(sid_res)
                vp = res.get("vault_path")
                if isinstance(vp, str) and vp in changed_note_rels:
                    ref_notes.add(vp)
        if ref_routes:
            reasons.append(f"references {_plural(len(ref_routes), 'changed route')}")
        if ref_sources:
            reasons.append(f"references {_plural(len(ref_sources), 'changed source')}")
        if ref_notes:
            reasons.append(f"references {_plural(len(ref_notes), 'changed note')}")
        if ref_concepts:
            reasons.append(f"teaches {_plural(len(ref_concepts), 'changed topic')}")
        if reasons:
            study_maps_out.append(AffectedStudyMap(smid, uid, tuple(reasons)))

    # 5. Explanations & notes (edited vs quoting changed pages/materials vs about changed topics)
    edited_notes_out: list[AffectedNote] = []
    quoting_pages_out: list[AffectedNote] = []
    about_topics_out: list[AffectedNote] = []

    all_changed_rels = set(changed_material_pages) | changed_material_whole
    mat_idx = _build_material_index(after_repo, s_after) if (all_changed_rels or changed_sources) else None
    for nid in sorted(set(before_repo.notes) | set(after_repo.notes)):
        note = after_repo.notes.get(nid) or before_repo.notes[nid]
        title = str(note.meta.get("title") or nid)
        role = str(note.meta.get("role") or "")
        if nid in changed_notes:
            status_lbl = (
                "added"
                if nid not in before_repo.notes
                else ("removed" if nid not in after_repo.notes else "edited")
            )
            edited_notes_out.append(AffectedNote(nid, title, role, "edited", (status_lbl,)))
            continue

        if mat_idx is not None:
            file_cites, cited_srcs, body_pages = _note_material_citations(
                after_repo, note, mat_idx.sha_to_rels
            )
            quote_reasons: list[str] = []
            for rel in sorted(all_changed_rels):
                if rel in file_cites:
                    note_rngs = file_cites[rel]
                    chg_rngs = sorted(changed_material_pages.get(rel, ()))
                    if rel in changed_material_whole or not chg_rngs or not note_rngs:
                        quote_reasons.append(f"cites {PurePosixPath(rel).name}")
                    elif _ranges_overlap(note_rngs, chg_rngs):
                        quote_reasons.append(
                            f"quotes {PurePosixPath(rel).name} ({_format_ranges(merge_page_ranges(note_rngs))})"
                        )
            # Also match source-level + overlapping body page mentions
            for sid in sorted(cited_srcs & changed_sources):
                quote_reasons.append(f"cites changed source {sid}")
            if not quote_reasons and cited_srcs and body_pages:
                for rel, chg_rngs_set in sorted(changed_material_pages.items()):
                    if (cited_srcs & mat_idx.rel_to_sources.get(rel, frozenset())) and _ranges_overlap(
                        body_pages, sorted(chg_rngs_set)
                    ):
                        quote_reasons.append(
                            f"quotes {PurePosixPath(rel).name} ({_format_ranges(merge_page_ranges(sorted(chg_rngs_set)))})"
                        )

            if quote_reasons:
                quoting_pages_out.append(
                    AffectedNote(nid, title, role, "quotes_changed_page", tuple(dict.fromkeys(quote_reasons)))
                )
                continue

        overlap_concepts = sorted(set(_str_list(note.meta.get("concepts"))) & changed_concepts)
        if overlap_concepts:
            about_topics_out.append(
                AffectedNote(
                    nid,
                    title,
                    role,
                    "about_changed_topic",
                    tuple(f"about {c}" for c in overlap_concepts),
                )
            )

    # 6. Affected lineage claims (only load ledger when routes, units, or notes moved)
    lineage_out: list[AffectedClaim] = []
    if changed_routes or changed_units or changed_note_rels:
        resolved_ledger = _safe_load_ledger(after_repo.root, ledger)
        changed_node_ids: set[str] = set()
        for uid in changed_units:
            b_nodes = {str(n.get("id")): n for n in s_before.points.get(uid, ()) if n.get("id")}
            a_nodes = {str(n.get("id")): n for n in s_after.points.get(uid, ()) if n.get("id")}
            for node_id in set(b_nodes) | set(a_nodes):
                if b_nodes.get(node_id) != a_nodes.get(node_id):
                    changed_node_ids.add(node_id)

        for claim_id in sorted(resolved_ledger):
            rec = resolved_ledger[claim_id]
            reason = ""
            if rec.claim_kind == "route-covers":
                rid = claim_id.removeprefix("covers:")
                if rid in changed_routes:
                    reason = f"route {rid} changed"
                else:
                    for node_id in changed_node_ids:
                        if node_id in rec.statement or any(
                            k == f"node-content:{node_id}" for k, _ in rec.derived_from.source_hashes
                        ):
                            reason = f"covered node {node_id} changed"
                            break
            elif rec.claim_kind == "dossier-freshness":
                uid = claim_id.removeprefix("dossier:material-synthesis-")
                if uid in changed_units or any(
                    (s_before.places.get(r) or s_after.places.get(r) or {}).get("unit") == uid
                    for r in changed_routes
                ):
                    reason = f"unit {uid} routes or scope changed"
            if not reason and changed_note_rels:
                for sh_key, _ in rec.derived_from.source_hashes:
                    if sh_key.startswith("file:") and sh_key[5:] in changed_note_rels:
                        reason = f"depends on {sh_key[5:]}"
                        break
            if reason:
                lineage_out.append(AffectedClaim(claim_id, rec.claim_kind, rec.status, reason))

    # 7. Plain-language learner summary
    parts: list[str] = []
    if lecture_answers:
        parts.append(_plural(len(lecture_answers), "lecture answer"))
    if topic_answers:
        parts.append(_plural(len(topic_answers), "topic answer"))
    pr_total = len(practice_topic_answers) + len(practice_lecture_answers)
    if pr_total:
        parts.append(_plural(pr_total, "practice list"))
    if study_maps_out:
        parts.append(_plural(len(study_maps_out), "study map"))
    if quoting_pages_out:
        parts.append(
            f"{_plural(len(quoting_pages_out), 'explanation')} that "
            + ("quotes this page" if len(quoting_pages_out) == 1 else "quote these pages")
        )
    if edited_notes_out:
        parts.append(_plural(len(edited_notes_out), "edited note"))
    if lineage_out:
        parts.append(_plural(len(lineage_out), "lineage claim"))

    summary = ", ".join(parts) if parts else "no visible learner-facing answers affected"
    return ChangeImpactReport(
        summary=summary,
        changed_record_count=changed_record_count,
        lecture_answers=tuple(lecture_answers),
        topic_answers=tuple(topic_answers),
        practice_topic_answers=tuple(practice_topic_answers),
        practice_lecture_answers=tuple(practice_lecture_answers),
        study_maps=tuple(study_maps_out),
        explanations_quoting_changed_pages=tuple(quoting_pages_out),
        edited_notes=tuple(edited_notes_out),
        notes_about_changed_topics=tuple(about_topics_out),
        lineage_claims=tuple(lineage_out),
        candidate_topics_checked=len(candidates),
        total_topics=len(set(s_before.concepts) | set(s_after.concepts)),
    )


# ---------------------------------------------------------------------------
# Reverse impact: "what rests on this page / file / source / route / concept?"
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RestingItem:
    """One artifact resting on a queried material, page, source, route, or concept."""

    kind: str
    id: str
    title: str
    match_scope: str  # "page-overlap" | "whole-file" | "source-level" | "direct"
    detail: str


@dataclass(frozen=True)
class ReverseImpactReport:
    """Everything in the repository resting on a target (and optional page range)."""

    target: str
    target_kind: str  # "material" | "source" | "route" | "concept" | "unknown"
    resolved_materials: tuple[str, ...] = ()
    resolved_sources: tuple[str, ...] = ()
    pages: tuple[tuple[int, int], ...] = ()
    summary: str = ""
    routes: tuple[RestingItem, ...] = ()
    study_maps: tuple[RestingItem, ...] = ()
    explanations_and_notes: tuple[RestingItem, ...] = ()
    concepts: tuple[RestingItem, ...] = ()
    relations: tuple[RestingItem, ...] = ()
    lecture_answers: tuple[RestingItem, ...] = ()
    topic_answers: tuple[RestingItem, ...] = ()
    lineage_claims: tuple[RestingItem, ...] = ()

    def to_dict(self) -> dict[str, object]:
        def _pack(items: Sequence[RestingItem]) -> list[dict[str, str]]:
            return [
                {
                    "id": x.id,
                    "title": x.title,
                    "match_scope": x.match_scope,
                    "detail": x.detail,
                }
                for x in items
            ]

        return {
            "target": self.target,
            "target_kind": self.target_kind,
            "resolved_materials": list(self.resolved_materials),
            "resolved_sources": list(self.resolved_sources),
            "pages": [[a, b] for a, b in self.pages],
            "summary": self.summary,
            "counts": {
                "routes": len(self.routes),
                "study_maps": len(self.study_maps),
                "explanations_and_notes": len(self.explanations_and_notes),
                "concepts": len(self.concepts),
                "relations": len(self.relations),
                "lecture_answers": len(self.lecture_answers),
                "topic_answers": len(self.topic_answers),
                "lineage_claims": len(self.lineage_claims),
            },
            "routes": _pack(self.routes),
            "study_maps": _pack(self.study_maps),
            "explanations_and_notes": _pack(self.explanations_and_notes),
            "concepts": _pack(self.concepts),
            "relations": _pack(self.relations),
            "lecture_answers": _pack(self.lecture_answers),
            "topic_answers": _pack(self.topic_answers),
            "lineage_claims": _pack(self.lineage_claims),
        }


def _resolve_target(
    repo: Repo,
    s: Surroundings,
    mat_idx: _MaterialIndex,
    target: str,
) -> tuple[str, set[str], set[str], set[str]]:
    """Resolve ``target`` into ``(kind, material_rels, source_ids, shas)``."""
    raw = target.strip()
    if raw in repo.concepts:
        return "concept", set(), set(), set()
    if raw in s.places:
        route = s.places[raw]
        sid = str(route.get("source_id") or "")
        rels = set(route_material_files(repo, sid, route))
        shas = set().union(*(mat_idx.rel_to_shas.get(r, frozenset()) for r in rels))
        return "route", rels, ({sid} if sid else set()), shas
    if raw in repo.sources:
        rels = set(mat_idx.source_to_rels.get(raw, frozenset()))
        shas = set().union(*(mat_idx.rel_to_shas.get(r, frozenset()) for r in rels))
        return "source", rels, {raw}, shas

    # material:// URI
    if raw.startswith(MATERIAL_SCHEME):
        rel_u = _materials_rel_from_uri(repo, raw)
        auth = material_uri_authority(raw)
        if rel_u is not None:
            srcs = set(mat_idx.rel_to_sources.get(rel_u, frozenset()))
            if auth and auth in repo.sources:
                srcs.add(auth)
            return "material", {rel_u}, srcs, set(mat_idx.rel_to_shas.get(rel_u, frozenset()))
        if auth and auth in repo.sources:
            rels = set(mat_idx.source_to_rels.get(auth, frozenset()))
            shas = set().union(*(mat_idx.rel_to_shas.get(r, frozenset()) for r in rels))
            return "source", rels, {auth}, shas

    # SHA-256 hex or >=12-char prefix (with optional sha256: prefix)
    hex_cand = raw.removeprefix("sha256:").lower()
    if _HEX_RE.fullmatch(hex_cand):
        matched_shas = {h for h in mat_idx.sha_to_rels if h.startswith(hex_cand)}
        if matched_shas:
            rels = set().union(*(mat_idx.sha_to_rels[h] for h in matched_shas))
            srcs = set().union(*(mat_idx.rel_to_sources.get(r, frozenset()) for r in rels))
            return "material", rels, srcs, matched_shas

    # Exact materials-relative path (strip optional leading "materials/")
    norm = raw.removeprefix("materials/")
    all_known_rels = set(mat_idx.rel_to_shas) | set(mat_idx.rel_to_sources)
    if norm in all_known_rels:
        return (
            "material",
            {norm},
            set(mat_idx.rel_to_sources.get(norm, frozenset())),
            set(mat_idx.rel_to_shas.get(norm, frozenset())),
        )

    # Suffix / basename match across known materials-relative paths
    suffix_hits = sorted(
        r for r in all_known_rels if r == norm or r.endswith("/" + norm)
    )
    if suffix_hits:
        rels = set(suffix_hits)
        srcs = set().union(*(mat_idx.rel_to_sources.get(r, frozenset()) for r in rels))
        shas = set().union(*(mat_idx.rel_to_shas.get(r, frozenset()) for r in rels))
        return "material", rels, srcs, shas

    return "unknown", set(), set(), set()


def what_rests_on(
    repo: Repo,
    target: str,
    *,
    pages: str | None = None,
    ledger: Mapping[str, ClaimLineage] | None = None,
) -> ReverseImpactReport:
    """Answer the reverse dependency query: what rests on ``target`` (and optional ``pages``)?"""
    page_filter = parse_page_filter(pages)
    s = build_surroundings(repo)
    mat_idx = _build_material_index(repo, s)
    resolved_ledger = _safe_load_ledger(repo.root, ledger)
    u2c, n2c, r2sc, _ = _build_reverse_indices(s)

    target_kind, target_rels, target_sources, target_shas = _resolve_target(
        repo, s, mat_idx, target
    )
    if target_kind == "unknown":
        return ReverseImpactReport(
            target=target,
            target_kind="unknown",
            pages=page_filter,
            summary=f"nothing in the repository matched {target!r}",
        )

    routes_out: list[RestingItem] = []
    matched_rids: set[str] = set()
    affected_units: dict[str, list[str]] = {}
    affected_topics: dict[str, list[str]] = {}
    concepts_out: list[RestingItem] = []
    relations_out: list[RestingItem] = []
    notes_out: list[RestingItem] = []
    study_maps_out: list[RestingItem] = []
    lineage_out: list[RestingItem] = []

    if target_kind == "concept":
        cid = target.strip()
        label = str(s.concepts.get(cid, repo.concepts[cid]).get("label") or cid)
        affected_topics.setdefault(cid, []).append("target topic")
        for uid, pt_title, _, _ in linked_points(s, cid):
            affected_units.setdefault(uid, []).append(f"teaches {label} ({pt_title})")
        for rel in repo.relations:
            if rel.get("status", "active") in ("retracted", "vetoed"):
                continue
            f_id, t_id = rel.get("from"), rel.get("to")
            if cid in (f_id, t_id):
                other = str(t_id if f_id == cid else f_id)
                rtype = str(rel.get("type") or "")
                relations_out.append(
                    RestingItem("relation", f"{f_id}->{t_id}", f"{f_id} {rtype} {t_id}", "direct", str(rel.get("context") or ""))
                )
                affected_topics.setdefault(other, []).append(f"connected via {rtype}")
        pats = s.index.patterns.get(cid, ())
        for rid in sorted(s.places):
            route = s.places[rid]
            covers = _str_list(route.get("covers"))
            covered_match = any(cid in n2c.get(nid, ()) for nid in covers)
            step_match = cid in r2sc.get(rid, ())
            name_match = bool(pats) and names_topic(
                pats, s.place_text.get(rid, ""), taught=(str(route.get("unit") or "") in affected_units)
            )
            if covered_match or step_match or name_match:
                matched_rids.add(rid)
                routes_out.append(
                    RestingItem("route", rid, str(route.get("title") or rid), "direct", str(route.get("locator") or ""))
                )
        for nid in sorted(repo.notes):
            note = repo.notes[nid]
            if cid in _str_list(note.meta.get("concepts")):
                notes_out.append(
                    RestingItem("note", nid, str(note.meta.get("title") or nid), "direct", str(note.meta.get("role") or ""))
                )
        for smid in sorted(repo.study_maps):
            sm = repo.study_maps[smid]
            hit_stages = [
                str(st.get("id") or st.get("title") or "")
                for st in (sm.data.get("stages") or ())
                if isinstance(st, Mapping) and cid in _str_list(st.get("concepts"))
            ]
            if hit_stages:
                study_maps_out.append(
                    RestingItem("study_map", smid, str(sm.data.get("unit_id") or smid), "direct", ", ".join(hit_stages))
                )
    else:
        # Target is material, source, or route
        route_ids_to_scan = [target.strip()] if target_kind == "route" else sorted(s.places)
        for rid in route_ids_to_scan:
            route = s.places[rid]
            sid_r = str(route.get("source_id") or "")
            r_files = route_material_files(repo, sid_r, route)
            if target_kind == "route":
                hit_file = True
                hit_src = True
            elif target_kind == "material":
                hit_file = bool(r_files & target_rels)
                hit_src = False
            else:
                hit_file = bool(r_files & target_rels)
                hit_src = sid_r in target_sources

            if not (hit_file or hit_src):
                continue

            loc = str(route.get("locator") or "")
            r_pages = parse_locator_page_ranges(loc)
            if page_filter:
                if r_pages:
                    if not _ranges_overlap(r_pages, page_filter):
                        continue
                    scope = "page-overlap"
                else:
                    scope = "whole-file"
            else:
                scope = "direct" if target_kind == "route" else ("whole-file" if hit_file else "source-level")

            matched_rids.add(rid)
            routes_out.append(RestingItem("route", rid, str(route.get("title") or rid), scope, loc))
            uid = str(route.get("unit") or "")
            if uid:
                affected_units.setdefault(uid, []).append(f"route {rid}")
            # Topics resting on this route (covered nodes + stage concepts + named places)
            for node_id in _str_list(route.get("covers")):
                for cid in n2c.get(node_id, ()):
                    affected_topics.setdefault(cid, []).append(f"route {rid}")
            for cid in r2sc.get(rid, ()):
                affected_topics.setdefault(cid, []).append(f"study-step route {rid}")
            rtext = s.place_text.get(rid, "")
            if rtext:
                for cid, pats in s.index.patterns.items():
                    taught_here = uid in {u for u, *_ in linked_points(s, cid)} if uid else False
                    if names_topic(pats, rtext, taught=taught_here):
                        affected_topics.setdefault(cid, []).append(f"named in route {rid}")

        # Study maps referencing matched routes, material vault_path, or target sources
        for smid in sorted(repo.study_maps):
            sm = repo.study_maps[smid]
            uid_sm = str(sm.data.get("unit_id") or "")
            hits: list[str] = []
            scope_sm = "whole-file"
            for stage in sm.data.get("stages") or ():
                if not isinstance(stage, Mapping):
                    continue
                st_id = str(stage.get("id") or stage.get("title") or "")
                stage_rids = _stage_route_ids(stage)
                if any(rid in matched_rids for rid in stage_rids):
                    hits.append(st_id)
                    scope_sm = "page-overlap" if page_filter else "direct"
                    continue
                if target_kind == "route":
                    continue
                for res in stage.get("resources") or ():
                    if not isinstance(res, Mapping):
                        continue
                    res_sid = str(res.get("source_id") or "")
                    res_vp_rel = _materials_rel_from_uri(repo, res.get("vault_path"))
                    res_loc = str(res.get("locator") or "")
                    res_pages = parse_locator_page_ranges(res_loc)
                    if target_kind == "material":
                        match_res = res_vp_rel in target_rels
                    else:
                        match_res = (res_vp_rel in target_rels) or (res_sid in target_sources)
                    if not match_res:
                        continue
                    if page_filter and res_pages and not _ranges_overlap(res_pages, page_filter):
                        continue
                    hits.append(st_id)
                    if page_filter and res_pages:
                        scope_sm = "page-overlap"
                    break
            if hits:
                study_maps_out.append(
                    RestingItem("study_map", smid, uid_sm or smid, scope_sm, ", ".join(dict.fromkeys(hits)))
                )
                if uid_sm:
                    affected_units.setdefault(uid_sm, []).append(f"study map {smid}")

        # Concept description_evidence & relation evidence citing target material/source/page
        if target_kind in ("material", "source"):
            for cid in sorted(repo.concepts):
                cdata = repo.concepts[cid]
                for ev in cdata.get("description_evidence") or ():
                    if not isinstance(ev, Mapping):
                        continue
                    ev_rel = str(ev.get("material_relpath") or "")
                    ev_sha = str(ev.get("file_sha256") or "").removeprefix("sha256:").lower()
                    ev_sid = str(ev.get("source_id") or "")
                    ev_page = ev.get("page")
                    if target_kind == "material":
                        matched_ev = (ev_rel in target_rels) or (ev_sha in target_shas)
                    else:
                        matched_ev = (ev_sid in target_sources) or (ev_rel in target_rels) or (ev_sha in target_shas)
                    if not matched_ev:
                        continue
                    if page_filter:
                        if not isinstance(ev_page, int) or not _ranges_overlap([(ev_page, ev_page)], page_filter):
                            continue
                        ev_scope = "page-overlap"
                    else:
                        ev_scope = "direct"
                    concepts_out.append(
                        RestingItem(
                            "concept",
                            cid,
                            str(cdata.get("label") or cid),
                            ev_scope,
                            f"{PurePosixPath(ev_rel).name or ev_sid} p. {ev_page}" if ev_page else ev_rel or ev_sid,
                        )
                    )
                    affected_topics.setdefault(cid, []).append("definition evidence")
                    break

            for rel in repo.relations:
                if rel.get("status", "active") in ("retracted", "vetoed"):
                    continue
                f_id, t_id = str(rel.get("from") or ""), str(rel.get("to") or "")
                rtype = str(rel.get("type") or "")
                for ev in rel.get("evidence") or ():
                    if not isinstance(ev, Mapping):
                        continue
                    ev_rel = str(ev.get("material_relpath") or "")
                    ev_sha = str(ev.get("file_sha256") or "").removeprefix("sha256:").lower()
                    ev_sid = str(ev.get("source_id") or "")
                    ev_page = ev.get("page")
                    if target_kind == "material":
                        matched_ev = (ev_rel in target_rels) or (ev_sha in target_shas)
                    else:
                        matched_ev = (ev_sid in target_sources) or (ev_rel in target_rels) or (ev_sha in target_shas)
                    if not matched_ev:
                        continue
                    if page_filter:
                        if not isinstance(ev_page, int) or not _ranges_overlap([(ev_page, ev_page)], page_filter):
                            continue
                        ev_scope = "page-overlap"
                    else:
                        ev_scope = "direct"
                    relations_out.append(
                        RestingItem(
                            "relation",
                            f"{f_id}->{t_id}",
                            f"{f_id} {rtype} {t_id}",
                            ev_scope,
                            f"{PurePosixPath(ev_rel).name or ev_sid} p. {ev_page}" if ev_page else ev_rel or ev_sid,
                        )
                    )
                    if f_id in s.concepts:
                        affected_topics.setdefault(f_id, []).append("connection evidence")
                    if t_id in s.concepts:
                        affected_topics.setdefault(t_id, []).append("connection evidence")
                    break

        # Explanations & notes (material_analysis, obsidian:// links, material:// URIs, sources)
        for nid in sorted(repo.notes):
            note = repo.notes[nid]
            file_cites, cited_srcs, body_pages = _note_material_citations(
                repo, note, mat_idx.sha_to_rels
            )
            matched_rels = sorted(set(file_cites) & target_rels)
            matched_srcs = sorted(cited_srcs & target_sources) if target_kind == "source" else []
            if not matched_rels and not matched_srcs:
                # Also check direct obsidian SHA links even if SHA wasn't in manifest
                if target_shas:
                    obs_hits = [
                        (sha, pg)
                        for sha, pg in _extract_obsidian_material_links(note.body)
                        if sha in target_shas
                    ]
                    if obs_hits:
                        obs_rngs = [(pg, pg) for _, pg in obs_hits if pg is not None]
                        if not page_filter or not obs_rngs or _ranges_overlap(obs_rngs, page_filter):
                            scope_n = "page-overlap" if (page_filter and obs_rngs) else "whole-file"
                            notes_out.append(
                                RestingItem("note", nid, str(note.meta.get("title") or nid), scope_n, f"obsidian link ({len(obs_hits)})")
                            )
                continue

            best_scope = ""
            details: list[str] = []
            for rel_m in matched_rels:
                nrngs = file_cites[rel_m]
                if page_filter:
                    if nrngs:
                        if _ranges_overlap(nrngs, page_filter):
                            best_scope = "page-overlap"
                            details.append(f"{PurePosixPath(rel_m).name} pp. {_format_ranges(merge_page_ranges(nrngs))}")
                    else:
                        best_scope = best_scope or "whole-file"
                        details.append(f"{PurePosixPath(rel_m).name} (whole file)")
                else:
                    best_scope = "page-overlap" if nrngs else (best_scope or "whole-file")
                    details.append(
                        f"{PurePosixPath(rel_m).name}"
                        + (f" pp. {_format_ranges(merge_page_ranges(nrngs))}" if nrngs else "")
                    )
            if not details and matched_srcs:
                if page_filter:
                    if body_pages and _ranges_overlap(body_pages, page_filter):
                        best_scope = "page-overlap"
                        details.append(f"source {', '.join(matched_srcs)} + body page citation")
                else:
                    best_scope = "source-level"
                    details.append(f"source {', '.join(matched_srcs)}")
            if details:
                notes_out.append(
                    RestingItem(
                        "note",
                        nid,
                        str(note.meta.get("title") or nid),
                        best_scope or "whole-file",
                        "; ".join(details),
                    )
                )
                for c in _str_list(note.meta.get("concepts")):
                    if c in s.concepts:
                        affected_topics.setdefault(c, []).append(f"note {nid}")

    # Unit scope_sources matching target material/source (e.g. own slides)
    if target_kind in ("material", "source"):
        for uid, udata in sorted(s.units.items()):
            raw_scope = udata.get("scope_sources")
            for row in raw_scope if isinstance(raw_scope, list) else ():
                if not isinstance(row, Mapping):
                    continue
                rsid = str(row.get("source_id") or "")
                rloc = str(row.get("locator") or "")
                r_files = route_material_files(repo, rsid, {"locator": rloc})
                matched_scope = (
                    bool(r_files & target_rels)
                    if target_kind == "material"
                    else (rsid in target_sources or bool(r_files & target_rels))
                )
                if matched_scope:
                    affected_units.setdefault(uid, []).append(f"scope source ({row.get('authority') or 'source'})")
                    for c in u2c.get(uid, ()):
                        affected_topics.setdefault(c, []).append(f"lecture {uid} scope")
                    break

    # Lineage claims resting on matched routes / units
    for claim_id in sorted(resolved_ledger):
        rec = resolved_ledger[claim_id]
        if rec.claim_kind == "route-covers":
            rid = claim_id.removeprefix("covers:")
            if rid in matched_rids:
                lineage_out.append(RestingItem("lineage_claim", claim_id, rec.statement, "direct", rec.status))
        elif rec.claim_kind == "dossier-freshness":
            uid = claim_id.removeprefix("dossier:material-synthesis-")
            if uid in affected_units:
                lineage_out.append(RestingItem("lineage_claim", claim_id, rec.statement, "direct", rec.status))

    lecture_answers_out = [
        RestingItem(
            "lecture",
            uid,
            str(s.units[uid].get("title") or uid),
            "direct",
            "; ".join(dict.fromkeys(reasons)),
        )
        for uid, reasons in sorted(affected_units.items())
        if uid in s.units
    ]
    topic_answers_out = [
        RestingItem(
            "topic",
            cid,
            str(s.concepts[cid].get("label") or cid),
            "direct",
            "; ".join(dict.fromkeys(reasons)),
        )
        for cid, reasons in sorted(affected_topics.items())
        if cid in s.concepts
    ]

    parts: list[str] = []
    if routes_out:
        parts.append(_plural(len(routes_out), "route"))
    if study_maps_out:
        parts.append(_plural(len(study_maps_out), "study map"))
    if lecture_answers_out:
        parts.append(_plural(len(lecture_answers_out), "lecture answer"))
    if topic_answers_out:
        parts.append(_plural(len(topic_answers_out), "topic answer"))
    if notes_out:
        parts.append(_plural(len(notes_out), "explanation/note", "explanations/notes"))
    if concepts_out:
        parts.append(_plural(len(concepts_out), "topic definition"))
    if relations_out:
        parts.append(_plural(len(relations_out), "connection"))
    if lineage_out:
        parts.append(_plural(len(lineage_out), "lineage claim"))

    page_suffix = f" (pp. {_format_ranges(page_filter)})" if page_filter else ""
    label_target = (
        PurePosixPath(next(iter(target_rels))).name
        if len(target_rels) == 1 and target_kind == "material"
        else target
    )
    summary = (
        f"{', '.join(parts)} rest on {label_target}{page_suffix}"
        if parts
        else f"nothing rests on {label_target}{page_suffix}"
    )

    return ReverseImpactReport(
        target=target,
        target_kind=target_kind,
        resolved_materials=tuple(sorted(target_rels)),
        resolved_sources=tuple(sorted(target_sources)),
        pages=page_filter,
        summary=summary,
        routes=tuple(routes_out),
        study_maps=tuple(study_maps_out),
        explanations_and_notes=tuple(notes_out),
        concepts=tuple(concepts_out),
        relations=tuple(relations_out),
        lecture_answers=tuple(lecture_answers_out),
        topic_answers=tuple(topic_answers_out),
        lineage_claims=tuple(lineage_out),
    )
