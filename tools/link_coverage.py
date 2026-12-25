#!/usr/bin/env python3
"""Read-only coverage, second-reading sheet, partner and question signals for one course.

Usage:
    python tools/link_coverage.py [--root CORE] COURSE
    python tools/link_coverage.py [--root CORE] COURSE --sample SEED
    python tools/link_coverage.py [--root CORE] [COURSE] --partners
    python tools/link_coverage.py [--root CORE] --questions

COURSE is a module id, title, or short label such as M2, AML, Algo 2, Git or
Python. The tool reads Core records and the existing read-only material search
index; it never writes canonical data, suggestions, or any file. Partner
suggestions exclude every pair already stored as a relation, including
rejected (`vetoed`) and withdrawn (`retracted`) rows.
"""

from __future__ import annotations

import argparse
import collections
import itertools
import math
import random
import re
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from learning_os.derive.surroundings import Surroundings
    from learning_os.domain.snapshot import Repo

ROOT = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="link_coverage.py",
        description="Read-only topic-link coverage, second-reading samples and book-partner suggestions.",
    )
    parser.add_argument("--root", default=str(ROOT), help="Core repository root (default: this checkout)")
    parser.add_argument("course", nargs="?", help="module id, title or short label (for example M2, AML, Algo 2)")
    parser.add_argument("--sample", type=int, metavar="SEED", help="print the second-reading sheet for COURSE")
    parser.add_argument("--partners", action="store_true", help="print same-page partner suggestions")
    parser.add_argument("--questions", action="store_true", help="print topics and numbers from the private question log, never its words")
    return parser


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).casefold())


def _course_aliases(repo: Repo) -> dict[str, list[str]]:
    """Build deterministic short aliases from module ids/titles and parentheses."""
    aliases: dict[str, list[str]] = collections.defaultdict(list)
    for mid, module in sorted(repo.modules.items()):
        data = module.data if hasattr(module, "data") else module
        title = str(data.get("title") or "")
        tokens = [t for t in re.split(r"[^a-z0-9]+", mid.casefold()) if t]
        candidate_tokens = set(tokens)
        for start in range(len(tokens)):
            for end in range(start + 2, len(tokens) + 1):
                candidate_tokens.add("".join(tokens[start:end]))
        title_tokens = [t for t in re.split(r"[^a-z0-9]+", title.casefold()) if t]
        candidate_tokens.update(title_tokens)
        for start in range(len(title_tokens)):
            for end in range(start + 2, len(title_tokens) + 1):
                candidate_tokens.add("".join(title_tokens[start:end]))
        candidate_tokens.add(re.sub(r"[^a-z0-9]+", "", title.casefold()))
        for match in re.finditer(r"\(([^)]+)\)", title):
            candidate_tokens.add(_normalise(match.group(1)))
        for alias in candidate_tokens:
            if alias and mid not in aliases.setdefault(alias, []):
                aliases[alias].append(mid)
    return aliases


def resolve_course(repo: Repo, token: str) -> tuple[str, str, set[str], str]:
    """Return (label, module_id, unit_ids, explanation) for a course token."""
    data = token.strip()
    if data in repo.modules:
        return data, data, {uid for uid, unit in repo.units.items() if unit.module_id == data}, data
    if data in repo.units:
        unit = repo.units[data]
        return data, unit.module_id, {data}, data
    # exact title match first ("Python" must mean module-skill-python, not the
    # Python fluency module whose title contains it).
    exact_titles = [
        mid for mid, module in sorted(repo.modules.items())
        if str((module.data if hasattr(module, "data") else module).get("title") or "").casefold()
        == data.casefold()
    ]
    if len(exact_titles) == 1:
        mid = exact_titles[0]
        return data, mid, {uid for uid, unit in repo.units.items() if unit.module_id == mid}, data
    aliases = _course_aliases(repo)
    matches = aliases.get(_normalise(data), [])
    if len(matches) == 1:
        mid = matches[0]
        return data, mid, {uid for uid, unit in repo.units.items() if unit.module_id == mid}, data
    if len(matches) > 1:
        raise SystemExit(f"Course {data!r} is ambiguous: {', '.join(sorted(matches))}. Name the module id.")
    raise SystemExit(
        f"No course is called {data!r}. Modules: {', '.join(sorted(repo.modules))}."
    )


def _selected_units(
    repo: Repo, course_token: str | None,
) -> tuple[str | None, str | None, set[str] | None, str | None]:
    if course_token is None:
        return None, None, None, None
    label, module_id, unit_ids, note = resolve_course(repo, course_token)
    return label, module_id, unit_ids, note


def coverage_line(repo: Repo, surroundings: Surroundings, course_token: str | None) -> str:
    from learning_os.derive.surroundings import named_places

    label, _mid, unit_ids, _note = _selected_units(repo, course_token)
    if unit_ids is None:
        units = set(surroundings.points)
        course_label = "All courses"
    else:
        units = unit_ids
        course_label = str(label)
    points = {uid: [n for n in nodes if isinstance(n, dict)] for uid, nodes in surroundings.points.items() if uid in units}
    places = [p for p in surroundings.places.values() if p.get("unit") in units]
    linked = {
        str(n["id"]) for nodes in points.values() for n in nodes
        if n.get("concept_ids")
    }
    def looked(node: Mapping[str, object]) -> bool:
        return node.get("concept_ids") is not None
    named = set()
    for cid in surroundings.concepts:
        named.update(named_places(surroundings, cid))
    def covers(place: Mapping[str, object]) -> set[str]:
        raw = place.get("covers")
        return {str(item) for item in raw} if isinstance(raw, list) else set()
    a = [p for p in places if covers(p) & linked]
    b = [p for p in places if p not in a and p["id"] in named]
    c = [p for p in places if p not in a and p not in b]
    n_points = sum(len(nodes) for nodes in points.values())
    n_looked = sum(looked(n) for nodes in points.values() for n in nodes)
    tail = dict(collections.Counter(p["unit"] for p in c).most_common(6))
    return (
        f"{course_label}: {n_looked} of {n_points} lecture points looked at · {len(places)} places: "
        f"{len(a)} cover a linked point, {len(b)} name a topic, {len(c)} not reached {tail}"
    )


def sample_sheet(repo: Repo, surroundings: Surroundings, course_token: str, seed: int) -> str:
    label, _mid, unit_ids, _note = resolve_course(repo, course_token)
    units = [
        unit for uid, unit in sorted(
            surroundings.units.items(),
            key=lambda item: (item[1].get("module_id", ""), item[1].get("order") or 0, item[0]),
        )
        if uid in unit_ids
    ]
    links: list[tuple[Mapping[str, object], Mapping[str, object], str | None]] = []
    seen: list[str] = []
    for unit in units:
        kmap = unit.get("knowledge_map")
        nodes = kmap.get("nodes") if isinstance(kmap, Mapping) else None
        for node in nodes or []:
            if node.get("concept_ids") is None:
                continue
            for cid in node.get("concept_ids") or [None]:
                links.append((unit, node, cid))
                if cid and cid not in seen:
                    seen.append(cid)
    concepts = surroundings.concepts
    def lbl(cid: str) -> str:
        return str(concepts[cid].get("label", cid))
    def words(value: object) -> str:
        return " ".join(str(value or "").split())
    rng = random.Random(seed)
    drawn = sorted(rng.sample(range(len(links)), min(60, len(links))))
    topics = sorted(rng.sample(sorted(seen), min(20, len(seen))))
    relations = [
        rel for rel in repo.relations
        if rel.get("type") == "requires" and rel.get("status", "active") == "active"
        and (rel.get("from") in seen or rel.get("to") in seen)
    ]
    out = [
        f"# Second reading · {label} · seed {seed}\n",
        "For each number answer `ok` or `wrong: why`. Open the slides or the page; do not judge from memory.\n",
        f"## A · Must know first ({len(relations)}, all)\n",
        "Does the statement of the first topic contain a word, symbol or step that means the second? Not enough: it helps, it comes earlier, only one proof uses it.\n",
    ]
    for k, rel in enumerate(relations, 1):
        out.append(f"A{k}. **{lbl(rel['from'])}** needs **{lbl(rel['to'])}** · {words(rel.get('context')) or 'NO REASON'}")
    out.extend([
        "",
        f"## B · Links of lecture points ({len(drawn)} of {len(links)})\n",
        "Could a student answer a question about the topic after these slides alone? For `no topic`: is there really none in the list of topics?\n",
    ])
    for k, i in enumerate(drawn, 1):
        linked_unit, node, cid = links[i]
        out.append(
            f"B{k}. {linked_unit.get('title', '')} · *{node.get('title', '')}* → "
            f"**{lbl(cid) if cid else 'no topic'}** · {words(node.get('summary'))[:200]} · "
            f"slides: `los inspect {linked_unit.get('id', '')} --text`"
        )
    out.extend([
        "",
        f"## C · Meanings ({len(topics)} of {len(seen)})\n",
        "Is there a case in which the sentence is wrong? Is it free of formulas, courses and its own name?\n",
    ])
    for k, cid in enumerate(topics, 1):
        out.append(f"C{k}. **{lbl(cid)}**: {words(concepts[cid].get('description')) or 'NO MEANING'}")
    loose = [
        rel for rel in repo.relations
        if rel.get("status", "active") == "active" and rel.get("type") != "requires"
        and (rel.get("from") in seen or rel.get("to") in seen)
    ]
    out.extend([
        "",
        f"## D · Other connections of this course ({len(loose)}, all)\n",
        "Open the page. Do these words, read in their place, show this kind of connection by the table in FILING 6, in this direction? That the words stand there is checked already.\n",
    ])
    for k, rel in enumerate(loose, 1):
        out.append(f"D{k}. **{lbl(rel['from'])}** {rel.get('type')} **{lbl(rel['to'])}** · {words(rel.get('context')) or 'NO REASON'}")
    out.append(
        f"\nPasses when every wrong A and D is repaired, at most 1 of the {len(drawn)} in B and at most 1 of the {len(topics)} in C is wrong."
    )
    return "\n".join(out)


def _partner_names(repo: Repo) -> dict[str, list[str]]:
    from learning_os.domain.topic_names import strong
    out: dict[str, list[str]] = {}
    for cid, concept in repo.concepts.items():
        if concept.get("deprecated"):
            continue
        key = str(cid).removeprefix("concept-")
        out[key] = [name for name, guarded in strong(concept).items() if not guarded]
    return out


def _material_index(root: Path) -> Path:
    candidates = sorted((root / "generated/material-search").glob("index-*.sqlite3"),
                        key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise SystemExit(
            "No material search index found under generated/material-search; "
            "run .venv/bin/python tools/build_material_search_index.py first."
        )
    return candidates[-1]


def _pages_of(db_path: Path, all_names: dict[str, list[str]]) -> dict[str, set[tuple[str, int]]]:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        material = dict(db.execute("select sha256, material from docs"))
        pages: dict[str, set[tuple[str, int]]] = {}
        for topic, names in all_names.items():
            found: set[tuple[str, int]] = set()
            for name in names:
                words = re.sub(r"[^\w\s]", " ", name).split()
                if not words:
                    continue
                query = f'"{" ".join(words)}"' + ("" if name.isupper() else "*")
                for sha, page_no in db.execute(
                    "select sha256, page_no from material_fts where material_fts match ?", (query,)
                ):
                    found.add((sha, page_no))
            pages[topic] = found
        count = collections.Counter(pair for values in pages.values() for pair in values)
        drop = {pair for pair, n in count.items() if n > 8}
        for sha, page_no, body in db.execute("select sha256, page_no, body from material_fts"):
            if 2 <= count.get((sha, page_no), 0) <= 8 and (
                len(re.findall(r"[A-Za-z)],? \d{1,4}(?=\s|$)|(?:\. ?){6,}", body))
                / (len(body.split()) or 1) > 0.08
                or re.search(r"agenda|contents|inhalt|summary|q&a", body[:160].lower())
                or re.search(r"Modulliste|StuPO", material.get(sha, ""))
            ):
                drop.add((sha, page_no))
        return {topic: values - drop for topic, values in pages.items()}
    finally:
        db.close()


Pair = frozenset[str]
#: How much each sign counts, and how many suggestions are worth reading. Measured by hiding
#: each stored connection once and by judging the first suggestions blind.
SHARED_PAGES, SHARED_WORDS, SAME_LECTURES = 3, 1, 1
SHOWN_PAIRS = 100


def _shared_pages(pages: Mapping[str, set[tuple[str, int]]]) -> dict[Pair, float]:
    out: dict[Pair, float] = {}
    for a, b in itertools.combinations(sorted(pages), 2):
        common = pages[a] & pages[b]
        if common:
            books = len({sha for sha, _page in common})
            out[frozenset((a, b))] = (
                len(common) / math.sqrt(len(pages[a]) * len(pages[b])) * math.log2(1 + books)
            )
    return out


def _shared_words(texts: Mapping[str, str]) -> dict[Pair, float]:
    """Words that names and descriptions of two topics have in common; a rare word counts more."""
    from learning_os.derive.retention import STOPWORDS
    counts = {
        topic: collections.Counter(
            word for word in re.findall(r"[^\W\d_]{3,}", text.casefold()) if word not in STOPWORDS
        )
        for topic, text in texts.items()
    }
    holders: dict[str, list[str]] = {}
    for topic in sorted(counts):
        for word in counts[topic]:
            holders.setdefault(word, []).append(topic)
    weight = {
        (topic, word): (1 + math.log(count)) * math.log(1 + len(texts) / len(holders[word]))
        for topic, words in counts.items() for word, count in words.items()
    }
    length = {
        topic: math.sqrt(sum(weight[topic, word] ** 2 for word in sorted(words)))
        for topic, words in counts.items()
    }
    out: dict[Pair, float] = {}
    for word in sorted(holders):
        for a, b in itertools.combinations(holders[word], 2):
            pair = frozenset((a, b))
            out[pair] = out.get(pair, 0.0) + weight[a, word] * weight[b, word] / (length[a] * length[b])
    return out


def _same_lectures(lectures: Iterable[Mapping[int, set[str]]]) -> dict[Pair, float]:
    """Topics of one lecture, or of lectures one or two apart, for each course."""
    out: dict[Pair, float] = {}
    for course in lectures:
        for order, here in course.items():
            for step, value in ((0, 1.0), (1, 0.5), (2, 0.25)):
                there = course.get(order + step, set())
                for pair in {frozenset((a, b)) for a in here for b in there if a != b}:
                    out[pair] = out.get(pair, 0.0) + value / math.log2(2 + len(here) + len(there))
    return out


def _places(sign: Mapping[Pair, float]) -> dict[Pair, float]:
    """How high two topics stand in each other's list: 1/10 for the first place, then less."""
    lists: dict[str, list[tuple[float, str]]] = {}
    for pair, value in sign.items():
        a, b = sorted(pair)
        lists.setdefault(a, []).append((-value, b))
        lists.setdefault(b, []).append((-value, a))
    out: dict[Pair, float] = {}
    for a, row in lists.items():
        for place, (_value, b) in enumerate(sorted(row)):
            pair = frozenset((a, b))
            out[pair] = out.get(pair, 0.0) + 1 / (10 + place)
    return out


def partner_pairs(
    pages: dict[str, set[tuple[str, int]]],
    excluded_pairs: set[Pair],
    *,
    texts: Mapping[str, str] | None = None,
    lectures: Iterable[Mapping[int, set[str]]] = (),
    course_topics: set[str] | None = None,
) -> tuple[list[tuple[str, str, int, float]], int, set[str]]:
    """Pure ranking and exclusion over precomputed page sets, topic texts and lectures.

    Returns (suggestions, best first; how many were left out; topics without any connection).
    """
    score: dict[Pair, float] = {}
    for weight, sign in (
        (SHARED_PAGES, _shared_pages(pages)),
        (SHARED_WORDS, _shared_words({topic: (texts or {}).get(topic, "") for topic in pages})),
        (SAME_LECTURES, _same_lectures(lectures)),
    ):
        for pair, value in _places(sign).items():
            score[pair] = score.get(pair, 0.0) + weight * value
    ranked: list[tuple[float, str, str]] = []
    for pair, value in score.items():
        if pair <= pages.keys() and (course_topics is None or pair & course_topics):
            a, b = sorted(pair)
            ranked.append((-value, a, b))
    best: list[tuple[str, str, int, float]] = []
    suppressed = 0
    for minus, a, b in sorted(ranked):
        if len(best) == SHOWN_PAIRS:
            break
        if frozenset((a, b)) in excluded_pairs:
            suppressed += 1
            continue
        best.append((a, b, len({sha for sha, _page in pages[a] & pages[b]}), -minus))
    return best, suppressed, set(pages) - {topic for pair in excluded_pairs for topic in pair}


def _topic_texts(repo: Repo) -> dict[str, str]:
    from learning_os.domain.topic_names import names as topic_names
    out: dict[str, str] = {}
    for cid, concept in repo.concepts.items():
        label, second, others = topic_names(concept)
        out[str(cid).removeprefix("concept-")] = " ".join(
            [label, second or "", *others, str(concept.get("description") or "")]
        )
    return out


def _lecture_topics(repo: Repo) -> list[dict[int, set[str]]]:
    courses: dict[str, dict[int, set[str]]] = {}
    for unit in repo.units.values():
        found = {
            str(cid).removeprefix("concept-")
            for node in ((unit.data.get("knowledge_map") or {}).get("nodes") or [])
            for cid in node.get("concept_ids") or []
        }
        if found:
            course = courses.setdefault(str(unit.data.get("module_id")), {})
            course.setdefault(int(unit.data.get("order") or 0), set()).update(found)
    return list(courses.values())


def partners_report(repo: Repo, root: Path, course_token: str | None) -> str:
    names = _partner_names(repo)
    db_path = _material_index(root)
    pages = _pages_of(db_path, names)
    _label, _mid, unit_ids, _note = _selected_units(repo, course_token)
    course_topics = None
    if unit_ids is not None:
        course_topics = set()
        for uid in unit_ids:
            for node in ((repo.units[uid].data.get("knowledge_map") or {}).get("nodes") or []):
                for cid in node.get("concept_ids") or []:
                    course_topics.add(str(cid).removeprefix("concept-"))
    excluded_pairs: set[frozenset[str]] = set()
    for rel in repo.relations:
        a = str(rel.get("from", "")).removeprefix("concept-")
        b = str(rel.get("to", "")).removeprefix("concept-")
        if a and b:
            excluded_pairs.add(frozenset((a, b)))
    kept, suppressed, alone = partner_pairs(
        pages, excluded_pairs, texts=_topic_texts(repo), lectures=_lecture_topics(repo),
        course_topics=course_topics,
    )
    lines = [
        f"{len(excluded_pairs)} stored relation pair(s) are connected, rejected or withdrawn; "
        f"{suppressed} partner suggestion(s) left out.",
        f"{len(alone)} topics without any connection: {', '.join(sorted(alone))}",
        f"{len(kept)} pairs to look at, best first (° touches a topic without connection; number of books):",
    ]
    for a, c, n_books, _score in kept:
        mark = "" if a not in alone and c not in alone else " °"
        lines.append(f"  {a} ~ {c}{mark}  {n_books}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.questions:
        if args.course or args.partners or args.sample is not None:
            parser.error("--questions stands alone; the question log is not kept per course")
        sys.path.insert(0, str(Path(args.root) / "tools"))
        from learning_os.store.chat_questions import question_log_report

        print(question_log_report())
        return 0
    if not args.partners and not args.course:
        parser.error("COURSE is required (unless --partners or --questions is given)")
    if args.sample is not None and args.partners:
        parser.error("choose --sample SEED or --partners, not both")
    sys.path.insert(0, str(Path(args.root) / "tools"))
    from learning_os.derive.surroundings import build_surroundings
    from learning_os.store.loading import load_repo

    root = Path(args.root).resolve()
    repo = load_repo(root)
    if args.partners:
        print(partners_report(repo, root, args.course))
        return 0
    surroundings = build_surroundings(repo)
    if args.sample is not None:
        print(sample_sheet(repo, surroundings, args.course, args.sample))
        return 0
    print(coverage_line(repo, surroundings, args.course))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
