"""Read-only compare / bridge / evidence candidates for selective retention.

Phase E E2/E3: retrieve existing notes over topic associations, note content,
material overlap and graph neighbours, with actual content and reasons, and
never store a similarity score or mutate the graph.  Empty or sparse corpora
return an honest empty result.  No separate index or similarity store exists:
this is a deterministic derivation over the loaded repository snapshot.
"""

from __future__ import annotations

import collections
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypedDict, cast

from learning_os.domain import note_form
from learning_os.domain.practice import PRACTICE_ROLES
from learning_os.domain.snapshot import Note, Repo
from learning_os.domain.topic_names import names as concept_names
from learning_os.store.derived.remembered import content_key, remembered

STOPWORDS = frozenset("""
a an and are as at be been being but by can could did do does for from had has
have here how if in into is it its may might more most not of on once only or
other our out over same should so some such than that the their them then there
these they this those through to too under up use used using was we were what
when where which while who will with would you your
ab aber alle allen aller alles als also am an andere anderen auch auf aus bei
beim bis bzw da dabei dadurch dafür damit dann daran darauf daraus darf darin
das dass dasselbe davon dazu dem den denn der deren des dessen die dies diese
diesem diesen dieser dieses doch dort durch ein eine einem einen einer eines
er es für gegen genau gibt gilt haben hat hatte hier ihr ihre ihrem ihren
ihrer im immer in indem ins ist je jede jedem jeden jeder jedes jedoch kann
kein keine keinen keiner können man mehr mit muss müssen nach nicht noch nur
ob oder ohne pro schon sei seien sein seine seinem seinen seiner seit sich sie
sind so soll sollen sowie statt über um und uns unter vom von vor war waren
warum was weil welche welchem welchen welcher welches wenig weniger wenn wer
werden wie wieso wir wird wo wobei worden wurde wurden zu zum zur zwei
zwischen
""".split()) - {"not", "if", "only", "kein", "keine", "keinen", "keiner", "nicht", "nur", "ohne", "wenn"}
_TERM_RE = re.compile(r"[A-Za-zÄÖÜäöüß0-9]+")
_LIMITS = {"compare": 2, "bridge": 2, "evidence": 1}
_EXCERPT_CHARS = 900
_PIECE_CHARS = 1800
_SHORT_PIECE = 200
#: The closest passage is judged word for word, the others only have to be recognised.
_PASSAGE_CHARS = (600, 300)
_SENTENCE_RE = re.compile(r"(?<=[.!?:;|])\s|\s(?=[-*] )")
_WORD_RE = re.compile(r"[^\W_]+")
_HEADING_RE = re.compile(r"^(#{1,4})[ \t]+(.*)$", re.M)
_FENCE_RE = re.compile(r"```.*?```", re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
#: Lists of headings or pages, never a passage that explains something.
_LIST_HEADINGS = ("contents", "inhalt", "sources", "quellen")


class _Piece(TypedDict):
    note: Note
    heading: str
    text: str


class _Binding(TypedDict):
    material: str
    digest: str
    start: int
    end: int
    pages: set[int]
    range: str


def _words(text: str) -> list[str]:
    return [
        word for word in (found.casefold() for found in _WORD_RE.findall(text or ""))
        if len(word) > 1 and word not in STOPWORDS
    ]


def note_pieces(note: Note) -> list[_Piece]:
    """One note cut at its headings, in pieces of at most 1,800 characters."""
    body = _COMMENT_RE.sub("", note.body or "")
    fences = [match.span() for match in _FENCE_RE.finditer(body)]
    heads = [
        (match.start(), match.end(), len(match.group(1)), match.group(2).strip())
        for match in _HEADING_RE.finditer(body)
        if not any(start <= match.start() < end for start, end in fences)
    ]
    if not heads or heads[0][0] > 0:
        heads.insert(0, (0, 0, 0, ""))
    out: list[_Piece] = []
    path: list[tuple[int, str]] = []
    for index, (_start, text_from, level, title) in enumerate(heads):
        text_to = heads[index + 1][0] if index + 1 < len(heads) else len(body)
        path = [(depth, name) for depth, name in path if depth < level]
        if level:
            path.append((level, title))
        if title.casefold().startswith(_LIST_HEADINGS):
            continue
        text = body[text_from:text_to].strip()
        for at in range(0, len(text), _PIECE_CHARS):
            part = text[at:at + _PIECE_CHARS]
            if len(part) >= _SHORT_PIECE or not out or len(out[-1]["text"]) + len(part) > _PIECE_CHARS:
                out.append({"note": note, "heading": " > ".join(name for _d, name in path), "text": part})
            else:
                # Too short to stand alone, never lost: it goes with the passage before it.
                out[-1]["text"] += part if at else f"\n\n{title}: {part}"
    if not out and body.strip():
        # A short note is one piece: its heading line is no passage of its own.
        text = _HEADING_RE.sub("", body, count=1).strip() if heads[0][2] else body.strip()
        out.append({
            "note": note, "heading": heads[0][3], "text": (text or body.strip())[:_PIECE_CHARS],
        })
    return out


class PassageIndex:
    """A single comparison population. Topic and global rarity stay independent."""

    def __init__(self, notes: Sequence[Note], root: Path | None = None) -> None:
        self.pieces: list[_Piece] = []
        self.counts: list[collections.Counter[str]] = []
        memory = remembered("passage-terms", root) if root is not None else None
        for note in notes:
            title = str(note.meta.get("title") or "")
            key = content_key(title, note.body)
            rows = memory.get(key) if memory is not None else None
            if not isinstance(rows, list):
                rows = [
                    [p["heading"], p["text"], dict(collections.Counter(
                        _words(f"{title} {p['heading']} {p['text']}")))]
                    for p in note_pieces(note)
                ]
                if memory is not None:
                    memory.put(key, rows)
            for heading, text, counts in rows:
                if not isinstance(heading, str) or not isinstance(text, str):
                    raise ValueError("invalid derived passage")
                self.pieces.append({"note": note, "heading": heading, "text": text})
                self.counts.append(collections.Counter(cast(dict[str, int], counts)))
        self.lengths = [count.total() for count in self.counts]
        self.average = max(1.0, sum(self.lengths) / max(1, len(self.lengths)))
        self.holders = collections.Counter(word for count in self.counts for word in count)


def _scored_pieces(
    notes: Sequence[Note] | PassageIndex, text: str,
) -> tuple[list[tuple[float, _Piece]], dict[str, float]]:
    """Every piece with what it shares with text (BM25), and how rare each word is."""
    index = notes if isinstance(notes, PassageIndex) else PassageIndex(notes)
    pieces, counts, lengths = index.pieces, index.counts, index.lengths
    average, holders = index.average, index.holders
    # Sorted, so that the same words always add up in the same order.
    rare = {
        word: math.log(1 + (len(pieces) - holders[word] + 0.5) / (holders[word] + 0.5))
        for word in sorted(set(_words(text)))
    }
    return [
        (sum(
            weight * count[word] * 2.2 / (count[word] + 1.2 * (0.25 + 0.75 * length / average))
            for word, weight in rare.items() if count[word]
        ), piece)
        for piece, count, length in zip(pieces, counts, lengths, strict=True)
    ], rare


def _best_pieces(notes: Sequence[Note], text: str) -> dict[str, tuple[float, _Piece]]:
    """The piece of every note that shares most with ``text``, by plain word search."""
    best: dict[str, tuple[float, _Piece]] = {}
    for value, piece in _scored_pieces(notes, text)[0]:
        known = best.get(piece["note"].id)
        if known is None or value > known[0]:
            best[piece["note"].id] = (value, piece)
    return best


def _window(text: str, rare: Mapping[str, float], size: int) -> str:
    """The stretch of ``size`` characters, from the start of a sentence, that shares most."""
    flat = " ".join(re.sub(r"\*\*|`", "", text).split())
    starts = [0, *(match.end() for match in _SENTENCE_RE.finditer(flat))]
    shared = [
        sum(rare.get(word, 0.0) for word in sorted(set(_words(flat[start:start + size]))))
        for start in starts
    ]
    start = starts[max(range(len(starts)), key=lambda index: (shared[index], -index))]
    return flat[start:start + size].strip()


def diversify_passages(
    scored_passages: Sequence[Mapping[str, object]],
    *,
    limit: int = 5,
    max_per_note: int = 2,
    reserved_distinct: int = 2,
) -> list[dict[str, object]]:
    """C1+ diversification: guarantee ``reserved_distinct`` distinct notes and cap ``max_per_note``.

    Preserves multi-passage coverage on long multi-section notes while preventing
    3-slot single-note monopolies (validated T3 E3.1 algorithm).
    """
    def _score_of(row: Mapping[str, object]) -> float:
        raw = row.get("score")
        return float(raw) if isinstance(raw, (int, float)) else 0.0

    def _piece_key(row: Mapping[str, object], fallback_idx: int) -> tuple[str, int]:
        nid = str(row.get("id") or "")
        pidx = row.get("piece_idx")
        return (nid, int(pidx) if isinstance(pidx, int) else fallback_idx)

    indexed = list(enumerate(scored_passages))
    indexed.sort(key=lambda item: (-_score_of(item[1]), item[0]))

    distinct_seeds: list[tuple[int, Mapping[str, object]]] = []
    seen_notes: set[str] = set()
    for orig_idx, row in indexed:
        if _score_of(row) <= 0.0 and distinct_seeds:
            break
        nid = str(row.get("id") or "")
        if nid not in seen_notes:
            distinct_seeds.append((orig_idx, row))
            seen_notes.add(nid)
        if len(distinct_seeds) >= reserved_distinct:
            break

    must_keep = {_piece_key(row, orig_idx) for orig_idx, row in distinct_seeds}
    picked: list[dict[str, object]] = []
    picked_keys: set[tuple[str, int]] = set()
    note_counts: collections.Counter[str] = collections.Counter()

    for orig_idx, row in indexed:
        if len(picked) >= limit:
            break
        key = _piece_key(row, orig_idx)
        nid = key[0]
        if key in picked_keys or note_counts[nid] >= max_per_note:
            continue
        remaining_needed = [
            s for s in distinct_seeds
            if _piece_key(s[1], s[0]) not in picked_keys
        ]
        slots_left = limit - len(picked)
        if key not in must_keep and slots_left <= len(remaining_needed):
            continue
        picked.append(dict(row))
        picked_keys.add(key)
        note_counts[nid] += 1

    for orig_idx, row in distinct_seeds:
        if len(picked) >= limit:
            break
        key = _piece_key(row, orig_idx)
        if key not in picked_keys:
            picked.append(dict(row))
            picked_keys.add(key)
            note_counts[key[0]] += 1
    return picked[:limit]


def extract_note_anchors(note: Note) -> list[tuple[str, set[int]]]:
    """Exact digest-pinned ``(sha256, pages)`` anchors — never cross-edition page numbers."""
    out: list[tuple[str, set[int]]] = []
    binding = _binding(note)
    if binding is not None:
        out.append((binding["digest"], set(binding["pages"])))
    raw_claims = note.meta.get("claims")
    if isinstance(raw_claims, list):
        for claim in raw_claims:
            if not isinstance(claim, Mapping):
                continue
            anchors = claim.get("evidence_anchors")
            if not isinstance(anchors, list):
                continue
            for anc in anchors:
                if not isinstance(anc, Mapping):
                    continue
                sha = str(anc.get("material_sha256") or "").removeprefix("sha256:")
                loc = anc.get("locator")
                if not isinstance(loc, Mapping):
                    continue
                st = loc.get("page_start", loc.get("page"))
                en = loc.get("page_end") or st
                if (
                    re.fullmatch(r"[0-9a-f]{64}", sha)
                    and isinstance(st, int) and not isinstance(st, bool)
                    and isinstance(en, int) and not isinstance(en, bool)
                ):
                    out.append((sha, set(range(st, en + 1))))
    return out


def evidence_overlap_bonus(
    holdout_anchors: Sequence[tuple[str, set[int]]],
    candidate_anchors: Sequence[tuple[str, set[int]]],
) -> float:
    """C2 exact digest-pinned ``(sha256, page)`` overlap bonus (never cross-edition)."""
    best = 0.0
    for h_sha, h_pages in holdout_anchors:
        for c_sha, c_pages in candidate_anchors:
            if h_sha != c_sha or not h_pages or not c_pages:
                continue
            if h_pages & c_pages:
                return 12.0
            dist = min(abs(a - b) for a in h_pages for b in c_pages)
            if dist <= 5 and best < 4.0:
                best = 4.0
    return best


def closest_passages(notes: Sequence[Note] | PassageIndex, text: str, limit: int = 5) -> list[dict[str, str]]:
    """Where a text comes closest to something already kept: shown, not judged.

    Plain word search needs no model. Applies C1+ passage diversification
    (max 2 per note, 2 reserved distinct notes when available) so a single long
    note never monopolizes 3+ slots.
    """
    scored, rare = _scored_pieces(notes, text)
    positive_rows = [
        {
            "id": piece["note"].id,
            "piece_idx": index,
            "score": value,
            "piece": piece,
        }
        for index, (value, piece) in enumerate(scored)
        if value > 0
    ]
    if not positive_rows:
        return []
    distinct_notes = {str(row["id"]) for row in positive_rows}
    if len(distinct_notes) >= 2:
        picked = diversify_passages(
            positive_rows, limit=limit, max_per_note=2, reserved_distinct=2,
        )
    else:
        positive_rows.sort(
            key=lambda row: (-float(cast(float, row["score"])), int(cast(int, row["piece_idx"])))
        )
        picked = positive_rows[:limit]
    return [
        {
            "id": cast(_Piece, row["piece"])["note"].id,
            "title": str(
                cast(_Piece, row["piece"])["note"].meta.get("title")
                or cast(_Piece, row["piece"])["note"].id
            ),
            "section": cast(_Piece, row["piece"])["heading"],
            "text": _window(
                cast(_Piece, row["piece"])["text"],
                rare,
                _PASSAGE_CHARS[min(rank, 1)],
            ),
        }
        for rank, row in enumerate(picked)
    ]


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


def note_beliefs(body: str) -> tuple[str, str, str]:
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


def comparable_notes(repo: Repo, *, about: str | None = None) -> list[Note]:
    """Current non-practice notes, optionally restricted to a resolved topic or anchor."""
    retired = {nid for note in repo.notes.values() if note.meta.get("state") != "deprecated"
               for nid in (note.meta.get("supersedes") or []) if isinstance(nid, str)}
    return [
        note
        for note in sorted(repo.notes.values(), key=lambda row: row.id)
        if note.id not in retired and note.meta.get("state") != "deprecated"
        and note.meta.get("role") not in PRACTICE_ROLES
        and (about is None or about in _note_topics(note))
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
    via: Sequence[str], topics: set[str], piece: _Piece,
) -> dict[str, object]:
    shows, needs, leaves_out = note_beliefs(note.body or "")
    # What he may already have is read whole; a neighbour only has to be recognised.
    longest = _PIECE_CHARS if lane == "compare" else _EXCERPT_CHARS
    excerpt = piece["text"]
    if len(excerpt) > longest:
        excerpt = excerpt[: longest - 1].rstrip() + "…"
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
        "section": piece["heading"],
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
    """Return bounded compare/bridge/evidence note candidates for one topic or note.

    Its own words choose the passage that is shown; for a new text see ``closest_passages``.
    """
    notes = comparable_notes(repo)
    seed_note = repo.notes.get(identifier)
    seed_topics: set[str] = set()
    seed_bindings: list[_Binding] = []
    seed_terms: set[str] = set()
    query = ""
    if identifier in repo.concepts:
        seed_topics.add(identifier)
        concept = repo.concepts[identifier]
        seed_terms |= _terms(str(concept.get("label") or ""))
        seed_terms |= _terms(str(concept.get("description") or ""))
        label, second, others = concept_names(concept)
        query = " ".join([label, second or "", *others, str(concept.get("description") or "")])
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
        query = f"{seed_note.meta.get('title') or ''} {seed_note.body or ''}"
        shows, needs, leaves_out = note_beliefs(seed_note.body or "")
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
            shows, needs, leaves_out = note_beliefs(note.body or "")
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
    passages = _best_pieces(candidate_notes, query)
    ranked: dict[str, list[tuple[float, float, str, dict[str, object]]]] = {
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
        value, piece = passages[note.id]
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
        ranked[lane].append((-len(via), -value, note.id, _candidate_row(
            repo, note, lane=lane, reason="; ".join(reasons), via=via,
            topics=topics, piece=piece,
        )))
    out: dict[str, list[dict[str, object]]] = {}
    for lane in ("compare", "bridge", "evidence"):
        rows = sorted(ranked[lane], key=lambda row: row[:3])[:_LIMITS[lane]]
        out[lane] = [candidate for _strength, _value, _id, candidate in rows]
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
