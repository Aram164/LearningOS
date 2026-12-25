"""Read-only compare / bridge / evidence candidates for selective retention.

Phase E E2/E3: retrieve existing notes over topic associations, note content,
material overlap and graph neighbours, with actual content and reasons, and
never store a similarity score or mutate the graph.  Empty or sparse corpora
return an honest empty result.  No separate index or similarity store exists:
this is a deterministic derivation over the loaded repository snapshot.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import TypedDict

from learning_os.domain import note_form
from learning_os.domain.practice import PRACTICE_ROLES
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import names as concept_names

STOPWORDS = frozenset("""
a an and are as at be been being but by can could did do does for from had has
have here how if in into is it its may might more most not of on once only or
other our out over same should so some such than that the their them then there
these they this those through to too under up use used using was we were what
when where which while who will with would you your
der ein eine einer eines einem einen und oder ist sind war waren wird werden
für von mit auf im in zu zum zur dass nicht sich als auch bei aus durch man
kann können sei seien gilt wenn dann das dies diese dieser dieses hier wie was
warum wieso ob es er sie wir
""".split())
_TERM_RE = re.compile(r"[A-Za-zÄÖÜäöüß0-9]+")
_LIMITS = {"compare": 2, "bridge": 2, "evidence": 1}
_EXCERPT_CHARS = 900


class _Binding(TypedDict):
    material: str
    digest: str
    start: int
    end: int
    pages: set[int]
    range: str


def _terms(text: str) -> set[str]:
    return {
        term.casefold()
        for term in _TERM_RE.findall(text or "")
        if len(term) >= 3 and term.casefold() not in STOPWORDS
    }


def _note_topics(note: Note) -> set[str]:
    topics: set[str] = set()
    concepts = note.meta.get("concepts")
    if isinstance(concepts, list):
        topics.update(str(value) for value in concepts if isinstance(value, str))
    binding = note.meta.get("material_analysis")
    if isinstance(binding, Mapping):
        anchors = binding.get("anchors")
        if isinstance(anchors, list):
            for anchor in anchors:
                if isinstance(anchor, Mapping) and isinstance(anchor.get("topic"), str):
                    topics.add(str(anchor["topic"]))
    return topics


def _binding(note: Note) -> _Binding | None:
    binding = note.meta.get("material_analysis")
    if not isinstance(binding, Mapping):
        return None
    digest = str(binding.get("recorded_source_digest") or "").removeprefix("sha256:")
    material = binding.get("material")
    inspected = binding.get("inspected_range")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(material, str)
        or not isinstance(inspected, Mapping)
        or type(inspected.get("start")) is not int
        or type(inspected.get("end")) is not int
    ):
        return None
    start, end = int(inspected["start"]), int(inspected["end"])
    return {
        "material": material,
        "digest": digest,
        "start": start,
        "end": end,
        "pages": set(range(start, end + 1)),
        "range": f"{start}-{end}" if start != end else str(start),
    }


def _beliefs(body: str) -> tuple[str, str, str]:
    """The note's own four-line facts where present."""
    shows = needs = leaves_out = ""
    for line in (body or "").splitlines():
        if line.startswith("- **Shows:**"):
            shows = line.split(":**", 1)[1].strip()
        elif line.startswith("- **Needs:**"):
            needs = line.split(":**", 1)[1].strip()
        elif line.startswith("- **Leaves out:**"):
            leaves_out = line.split(":**", 1)[1].strip()
    if not shows:
        shows = note_form.lead(body) or ""
    return shows, needs, leaves_out


def _label(repo: Repo, topic_id: str) -> str:
    concept = repo.concepts.get(topic_id)
    if concept is not None:
        return concept_names(concept)[0]
    return topic_id


def _active_notes(repo: Repo) -> list[Note]:
    return [
        note
        for note in sorted(repo.notes.values(), key=lambda row: row.id)
        if note.meta.get("state") != "deprecated"
        and note.meta.get("role") not in PRACTICE_ROLES
    ]


def _neighbour_topics(repo: Repo, topics: set[str]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for row in repo.relations:
        if row.get("status", "active") in ("retracted", "vetoed"):
            continue
        source, target = row.get("from"), row.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        kind = str(row.get("type") or "connection")
        if source in topics and target not in topics:
            out.setdefault(target, []).append((source, kind))
        if target in topics and source not in topics:
            out.setdefault(source, []).append((target, kind))
    return out


def _candidate_row(
    repo: Repo, note: Note, *, lane: str, reason: str,
    via: Sequence[str], topics: set[str],
) -> dict[str, object]:
    shows, needs, leaves_out = _beliefs(note.body or "")
    excerpt = " ".join((note.body or "").split())
    if len(excerpt) > _EXCERPT_CHARS:
        excerpt = excerpt[: _EXCERPT_CHARS - 1].rstrip() + "…"
    binding = _binding(note)
    row: dict[str, object] = {
        "id": note.id,
        "type": "note",
        "title": str(note.meta.get("title") or note.id),
        "shows": shows,
        "needs": needs,
        "leaves_out": leaves_out,
        "authorship": note.meta.get("authorship"),
        "role": note.meta.get("role"),
        "concepts": sorted(t for t in topics if t in repo.concepts),
        "excerpt": excerpt,
        "lane": lane,
        "reason": reason,
        "via": list(via),
    }
    if binding is not None:
        row["material"] = {
            "material": binding["material"],
            "recorded_source_digest": binding["digest"],
            "inspected_range": {"start": binding["start"], "end": binding["end"]},
        }
    return row


def retention_candidates(
    repo: Repo,
    identifier: str,
) -> dict[str, object]:
    """Return bounded compare/bridge/evidence note candidates for one topic or note."""
    notes = _active_notes(repo)
    seed_note = repo.notes.get(identifier)
    seed_topics: set[str] = set()
    seed_bindings: list[_Binding] = []
    seed_terms: set[str] = set()
    if identifier in repo.concepts:
        seed_topics.add(identifier)
        concept = repo.concepts[identifier]
        seed_terms |= _terms(str(concept.get("label") or ""))
        seed_terms |= _terms(str(concept.get("description") or ""))
        aliases = concept.get("aliases")
        if isinstance(aliases, list):
            seed_terms |= _terms(" ".join(str(a) for a in aliases if isinstance(a, str)))
    if seed_note is not None:
        if seed_note.meta.get("state") == "deprecated":
            seed_note = None
    seed_ids: set[str] = set()
    if seed_note is not None:
        seed_ids.add(seed_note.id)
        seed_topics |= _note_topics(seed_note)
        binding = _binding(seed_note)
        if binding is not None:
            seed_bindings.append(binding)
        shows, needs, leaves_out = _beliefs(seed_note.body or "")
        seed_terms |= _terms(str(seed_note.meta.get("title") or ""))
        seed_terms |= _terms(f"{shows} {needs} {leaves_out}")
        seed_terms |= _terms(seed_note.body or "")
        seed_ids.add(seed_note.id)
    for note in notes:
        if note.id in seed_ids:
            continue
        if _note_topics(note) & seed_topics:
            binding = _binding(note)
            if binding is not None:
                seed_bindings.append(binding)
            shows, needs, leaves_out = _beliefs(note.body or "")
            seed_terms |= _terms(f"{shows} {needs} {leaves_out}")
            seed_terms |= _terms(str(note.meta.get("title") or ""))

    neighbours = _neighbour_topics(repo, seed_topics)
    candidate_notes = [
        note for note in notes
        if note.id not in seed_ids and note.body and note.body.strip()
    ]
    document_frequency: dict[str, int] = {}
    note_terms: dict[str, set[str]] = {}
    for note in candidate_notes:
        terms = _terms(f"{note.meta.get('title') or ''} {note.body or ''}")
        note_terms[note.id] = terms
        for term in terms:
            document_frequency[term] = document_frequency.get(term, 0) + 1
    common = {
        term for term, count in document_frequency.items()
        if len(candidate_notes) >= 4 and count > max(2, len(candidate_notes) // 2)
    }
    ranked: dict[str, list[tuple[int, str, dict[str, object]]]] = {
        "compare": [], "bridge": [], "evidence": [],
    }
    for note in candidate_notes:
        topics = _note_topics(note)
        shared_topics = sorted(topics & seed_topics)
        binding = _binding(note)
        material_overlap = False
        overlap_reason = ""
        if binding is not None:
            for seed_binding in seed_bindings:
                if (
                    binding["digest"] == seed_binding["digest"]
                    and binding["pages"] & seed_binding["pages"]
                ):
                    material_overlap = True
                    overlap_reason = (
                        f"same source {binding['material']} pages {binding['range']}"
                    )
                    break
        shared_terms = sorted(
            (seed_terms & note_terms.get(note.id, set())) - common
        )
        bridge_topics = sorted(topics & set(neighbours))
        reasons: list[str] = []
        lane = ""
        if shared_topics:
            reasons.append(
                "same topic: " + ", ".join(_label(repo, topic) for topic in shared_topics)
            )
        if shared_terms:
            reasons.append("shares terms: " + ", ".join(shared_terms[:4]))
        if material_overlap:
            reasons.append(overlap_reason)
        if shared_topics or len(shared_terms) >= 2 or material_overlap:
            lane = "compare"
        elif bridge_topics:
            lane = "bridge"
            via_parts = []
            for topic in bridge_topics:
                for source, kind in neighbours.get(topic, ()):
                    via_parts.append(f"{_label(repo, source)} -[{kind}]-> {_label(repo, topic)}")
            reasons.append("through " + "; ".join(via_parts[:2]))
        if not lane:
            continue
        if lane == "compare" and material_overlap and not shared_topics and not shared_terms:
            # Pure page-overlap candidates are evidence to inspect as their own lane.
            lane = "evidence"
        via = [
            *[f"topic:{topic}" for topic in shared_topics],
            *[f"term:{term}" for term in shared_terms[:4]],
            *(["material"] if material_overlap else []),
            *[f"neighbour:{topic}" for topic in bridge_topics],
        ]
        ranked[lane].append((-len(via), note.id, _candidate_row(
            repo, note, lane=lane, reason="; ".join(reasons), via=via,
            topics=topics,
        )))
    out: dict[str, list[dict[str, object]]] = {}
    for lane in ("compare", "bridge", "evidence"):
        rows = sorted(ranked[lane], key=lambda row: row[:2])[:_LIMITS[lane]]
        out[lane] = [candidate for _strength, _id, candidate in rows]
    empty = not any(out[lane] for lane in out)
    result: dict[str, object] = {
        "about": identifier,
        "lane_limits": dict(_LIMITS),
        "compare": out["compare"],
        "bridge": out["bridge"],
        "evidence": out["evidence"],
        "searched": {
            "notes": len(candidate_notes),
            "topics": len(seed_topics),
            "neighbours": len(neighbours),
        },
        "empty_reason": (
            "no comparable artifact found in searched scope" if empty else None
        ),
    }
    return result
