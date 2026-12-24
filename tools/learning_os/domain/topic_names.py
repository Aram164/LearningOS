"""Pure word matching, plural/umlaut folding, topic/lecture recognition and language detection."""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass

ANGLES: tuple[str, ...] = (
    "course-aligned",
    "intuition",
    "derivation",
    "practice",
    "implementation",
)
OTHER: tuple[str, ...] = ("orientation", "advanced-reference", "unassessed")

KIND: dict[str, tuple[str, str, int]] = {
    "requires": ("needs", "needed for", 0),
    "builds-on": ("builds on", "extended by", 1),
    "derives": ("gives", "follows from", 2),
    "generalizes": ("general case of", "special case of", 3),
    "applies-in": ("used in", "uses", 4),
    "motivates": ("leads to", "answers a problem from", 5),
    "contrasts-with": ("not the same as", "not the same as", 6),
}

GENERIC: frozenset[str] = frozenset(
    {
        "estimation",
        "theorem",
        "method",
        "methods",
        "algorithm",
        "algorithms",
        "analysis",
        "network",
        "networks",
        "decomposition",
        "transform",
        "transforms",
        "tests",
        "test",
        "problem",
        "rule",
        "model",
        "models",
        "error",
    }
)

# Ordinary words or abbreviations that also name something else (MLE, conditioning, ANN, BFS).
# Unasked, they count only while the open lecture teaches the topic.
EVERYDAY: frozenset[str] = frozenset(
    {
        "MLE",
        "conditioning",
        "ANN",
        "BFS",
        "Folgen",
        "Reihen",
        "Series",
        "Graphen",
        "Wörterbuch",
        "Python",
        "GitHub",
        "Git",
        "Aufmerksamkeit",
        "Attention",
        "Kalibrierung",
        "Vollständigkeit",
        "Unabhängigkeit",
        "Musterlösungen",
        "Substitution",
        "Vorzeichen",
        "Stützstellen",
        "Einbettung",
        "Embedding",
        "Aggregation",
        "Dispatch",
        "Clustering",
        "Wiederherstellung",
        "Probability",
        "Wahrscheinlichkeit",
        "Differentiation",
        "Recovery",
    }
)

ORDINARY: frozenset[str] = frozenset(
    {
        "and",
        "und",
        "the",
        "der",
        "die",
        "das",
        "of",
        "von",
        "for",
        "in",
        "a",
        "ein",
        "eine",
        "beweis",
        "proof",
        "satz",
        "theorem",
        "regel",
    }
)

DE_WORDS: frozenset[str] = frozenset(
    {
        "der",
        "die",
        "das",
        "und",
        "ist",
        "ich",
        "mir",
        "nicht",
        "wie",
        "warum",
        "was",
        "wo",
        "ein",
        "eine",
        "einen",
        "zu",
        "zum",
        "zur",
        "mit",
        "auf",
        "für",
        "von",
        "den",
        "dem",
        "des",
        "bei",
        "nur",
        "gib",
        "erklär",
        "sich",
        "auch",
        "noch",
        "kann",
        "steht",
        "im",
    }
)

EN_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "is",
        "i",
        "me",
        "not",
        "how",
        "why",
        "what",
        "where",
        "a",
        "an",
        "to",
        "with",
        "on",
        "for",
        "of",
        "in",
        "only",
        "give",
        "explain",
        "it",
        "this",
        "that",
        "are",
        "do",
        "does",
        "can",
        "my",
        "show",
    }
)

ENDING = "(?:e|er|en|em|es)?"
PLAIN = str.maketrans("äöüÄÖÜ", "aouAOU")
_CODE = re.compile(r"^(?P<course>[A-Za-z]+)(?: (?:Lecture|Kapitel|Chapter))? 0*(?P<n>\d+)\b")
_SPLIT_TAIL_SKIP = frozenset({"bounds", "axioms", "mechanics", "optimization"})
_UMLAUT_WORD = re.compile(r"[äöüß]")


def fold(s: str) -> str:
    """Fold case, German umlauts, eszett and dashes for topic matching."""
    text = unicodedata.normalize("NFC", s).casefold()
    for src, dst in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss"), ("–", "-"), ("—", "-")):
        text = text.replace(src, dst)
    return re.sub(r"[\s\-_]+", " ", text).strip()


def cut(s: object, n: int) -> str:
    """Normalize whitespace and clip to ``n`` chars without breaking a word."""
    text = " ".join(str(s or "").split())
    if len(text) <= n:
        return text
    return text[: n - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def unit_name(title: object) -> str:
    """Short lecture label before a separator dash or colon."""
    head = re.split(r"\s+[—–:]\s+", str(title or ""))[0]
    return cut(head, 40)


def names(concept: Mapping[str, object]) -> tuple[str, str | None, list[str]]:
    """Return ``(label, first_alias, all_aliases)`` for one topic mapping."""
    label = str(concept["label"])
    raw_aliases = concept.get("aliases")
    aliases = (
        [item for item in raw_aliases if isinstance(item, str)]
        if isinstance(raw_aliases, list)
        else []
    )
    return label, (aliases[0] if aliases else None), aliases


def split_double(name: str) -> list[str]:
    """Split conjunctions and distribute trailing head nouns when meaningful."""
    parts = [
        re.sub(r"^(?:the|die|der|das) ", "", item.strip())
        for item in re.split(r",\s*(?:and |und )?| and | und ", name)
        if item.strip()
    ]
    if len(parts) < 2:
        return []
    out = [item for item in parts if not item.endswith("-")]
    tail = parts[-1].split()
    if len(tail) > 1 and tail[-1].lower() not in _SPLIT_TAIL_SKIP:
        out.extend(
            f"{item} {tail[-1]}"
            for item in parts[:-1]
            if len(item.split()) == 1 and not item.endswith("-")
        )
    return out


def strong(concept: Mapping[str, object]) -> dict[str, bool]:
    """Return ``{name: guarded}`` for one topic's recognizable names."""
    label, first, aliases = names(concept)
    out: dict[str, bool] = {}

    def add(word: str, sure: bool) -> None:
        one_word = len(word.split()) == 1 and "-" not in word
        loose = word in EVERYDAY or (
            one_word and not sure and bool(word) and (len(word) < 9 or word[0].islower())
        )
        out[word] = out.get(word, True) and loose

    for candidate in [label, *([first] if first else [])]:
        add(candidate, True)
        for piece in split_double(candidate):
            if candidate == label and len(piece.split()) == 1:
                out[piece] = out.get(piece, True)
            else:
                add(piece, False)

    for alias in aliases:
        if len(alias.split()) > 1 or "-" in alias:
            add(alias, True)
        elif alias.isupper() and 3 <= len(alias) <= 5 and alias != "PDF":
            add(alias, True)
        elif len(alias) >= 9 and alias[0].isupper() and alias[1:].islower():
            add(alias, False)

    for existing in list(out):
        words = existing.split()
        if (
            len(words) >= 3
            and words[-1].lower() in GENERIC
            and words[-2].lower() not in {"and", "of", "the", "und", "der", "des"}
        ):
            add(" ".join(words[:-1]), True)
    return out


def _word_pattern(word: str, last: bool) -> str:
    if word.isupper() or not word.isalpha():
        return re.escape(word)
    if last:
        match = re.fullmatch(r"(\w{5,}?)(?:en|e|s)", word)
        return re.escape(match.group(1) if match else word)
    match = re.fullmatch(r"(\w{4,}?)(?:e|er|en|em|es)", word)
    return re.escape(match.group(1) if match else word) + ENDING


def pattern(name: str) -> re.Pattern[str]:
    """Build whole-word/plural/inflected regex for a topic name."""
    plain = name.translate(PLAIN)
    words = plain.split()
    escaped = r"[\s\-]+".join(
        _word_pattern(word, idx == len(words) - 1) for idx, word in enumerate(words)
    )
    flags = 0 if (plain.isupper() and len(plain) <= 5) else re.I
    plural = "" if plain.isupper() else "(?:s|es|en|e|n|er|ern)?"
    return re.compile(rf"(?<![\w\-]){escaped}{plural}(?![\w])(?!-)", flags)


@dataclass(frozen=True)
class TopicNameIndex:
    """Precompiled name tables and whole-word patterns for active concepts."""

    concepts: dict[str, tuple[str, str | None, list[str]]]
    strong_names: dict[str, list[tuple[str, bool]]]
    patterns: dict[str, list[tuple[str, bool, re.Pattern[str]]]]


def build_topic_index(
    concepts: Mapping[str, Mapping[str, object]],
) -> TopicNameIndex:
    """Build a reusable index over active (non-deprecated) concepts."""
    parsed_names: dict[str, tuple[str, str | None, list[str]]] = {}
    strong_names: dict[str, list[tuple[str, bool]]] = {}
    patterns: dict[str, list[tuple[str, bool, re.Pattern[str]]]] = {}
    for cid, concept in concepts.items():
        if concept.get("deprecated"):
            continue
        parsed_names[cid] = names(concept)
        ordered = sorted(strong(concept).items(), key=lambda pair: (-len(pair[0]), pair[0]))
        strong_names[cid] = ordered
        patterns[cid] = [(word, guarded, pattern(word)) for word, guarded in ordered]
    return TopicNameIndex(
        concepts=parsed_names,
        strong_names=strong_names,
        patterns=patterns,
    )


def names_topic(
    topic_patterns: Sequence[tuple[str, bool, re.Pattern[str]]],
    text: str,
    *,
    taught: bool = False,
) -> bool:
    """Return True if ``text`` names the topic under its pattern table."""
    plain = text.translate(PLAIN)
    return any(pat.search(plain) for _, guarded, pat in topic_patterns if taught or not guarded)


def find(
    word: str,
    concepts: Mapping[str, Mapping[str, object]],
    *,
    index: TopicNameIndex | None = None,
) -> str | None:
    """Resolve an asked word to one unique active topic ID, or ``None``."""
    idx = index or build_topic_index(concepts)
    if word in idx.concepts:
        return word
    folded = fold(word)
    plain = word.translate(PLAIN)
    words = set(folded.split())
    tiers: list[list[str]] = [
        [
            cid
            for cid, (label, _, _) in idx.concepts.items()
            if folded in (fold(label), fold(cid.removeprefix("concept-")))
        ],
        [
            cid
            for cid, (_, _, aliases) in idx.concepts.items()
            if folded in {fold(alias) for alias in aliases}
        ],
        [
            cid
            for cid, entries in idx.strong_names.items()
            if folded in {fold(entry) for entry, _ in entries}
        ],
        [
            cid
            for cid, pats in idx.patterns.items()
            if any(pat.fullmatch(plain) for _, _, pat in pats)
        ],
        [
            cid
            for cid, (label, _, aliases) in idx.concepts.items()
            if words and any(words <= set(fold(cand).split()) for cand in (label, *aliases))
        ],
    ]
    for hit in tiers:
        if len(hit) == 1:
            return hit[0]
    return None


def nearest(
    word: str,
    concepts: Mapping[str, Mapping[str, object]],
    *,
    index: TopicNameIndex | None = None,
) -> list[str]:
    """Return closest matching topic IDs for a missed topic lookup."""
    idx = index or build_topic_index(concepts)
    query_words = [w for w in fold(word).split() if len(w) >= 4 and w not in ORDINARY]
    have: dict[str, set[str]] = {
        cid: {
            token
            for candidate in (label, *aliases)
            for token in fold(candidate).split()
            if len(token) >= 4 and token not in ORDINARY
        }
        for cid, (label, _, aliases) in idx.concepts.items()
    }
    score: dict[str, int] = {
        cid: sum(
            any(tok.startswith(qw) or qw.startswith(tok) for tok in have[cid]) for qw in query_words
        )
        for cid in idx.concepts
    }
    best = max(score.values(), default=0)
    if not best:
        vocab = sorted(set().union(*have.values())) if have else []
        close = {
            match
            for qw in query_words
            for match in difflib.get_close_matches(qw, vocab, n=2, cutoff=0.8)
        }
        score = {cid: len(close & have[cid]) for cid in idx.concepts}
        best = max(score.values(), default=0)
    return sorted(
        (cid for cid in idx.concepts if best and score[cid] == best),
        key=lambda cid: fold(idx.concepts[cid][0]),
    )


def _lecture_table(
    units: Mapping[str, Mapping[str, object]],
) -> tuple[dict[tuple[str, int], str], re.Pattern[str] | None]:
    lectures: dict[tuple[str, int], str] = {}
    for uid, unit in units.items():
        match = _CODE.match(str(unit.get("title") or ""))
        if match and match.group("course") != "Session":
            lectures[(match.group("course").lower(), int(match.group("n")))] = uid
    if not lectures:
        return lectures, None
    courses = "|".join(sorted({c for c, _ in lectures}, key=len, reverse=True))
    asked = re.compile(
        rf"(?<![\w-])(?:(?P<course>{courses})[ -]*)?"
        rf"(?P<word>lecture|vorlesung|vl|kapitel|kap\.?|chapter|ch\.?|l)?"
        rf"[ ]*0*(?P<n>\d{{1,2}})(?![\w.,:]\d|\w)",
        re.I,
    )
    return lectures, asked


def named_lecture(
    message: str,
    units: Mapping[str, Mapping[str, object]],
    open_unit: str | None = None,
) -> str | None:
    """Return the one lecture named in ``message``, or ``None`` if zero or several."""
    found = {uid for uid in units if re.search(rf"(?<![\w-]){re.escape(uid)}(?![\w-])", message)}
    lectures, asked = _lecture_table(units)
    if asked is not None:
        here = next((c for (c, _), u in lectures.items() if u == open_unit), None)
        own_words = (
            ("kap", "chapter", "ch")
            if here in ("analysis", "icop")
            else ("vorlesung", "lecture", "vl")
        )
        for match in asked.finditer(message):
            raw_word = match.group("word") or "-"
            course = match.group("course") or (
                here if raw_word.lower().startswith(own_words) else None
            )
            if not course:
                continue
            uid = lectures.get((course.lower(), int(match.group("n"))))
            if uid:
                found.add(uid)
    return found.pop() if len(found) == 1 else None


def recognise(
    message: str,
    concepts: Mapping[str, Mapping[str, object]],
    *,
    taught: Set[str] = frozenset(),
    index: TopicNameIndex | None = None,
    top: int = 2,
) -> list[tuple[str, str]]:
    """Recognise up to ``top`` longest non-overlapping topics in ``message``."""
    idx = index or build_topic_index(concepts)
    plain = message.translate(PLAIN)
    hits: list[tuple[int, int, str, str]] = []
    for cid, pats in idx.patterns.items():
        for name, guarded, pat in pats:
            match = pat.search(plain)
            if match and (not guarded or cid in taught):
                hits.append((-len(name), match.start(), cid, message[match.start() : match.end()]))
                break
    selected: list[tuple[int, str, str]] = []
    used: list[tuple[int, int]] = []
    for _, pos, cid, snippet in sorted(hits):
        end = pos + len(snippet)
        if any(pos < span_end and end > span_begin for span_begin, span_end in used):
            continue
        used.append((pos, end))
        selected.append((pos, cid, snippet))
    return [(cid, snippet) for _, cid, snippet in sorted(selected[:top])]


def language(message: str, last: str = "en") -> str:
    """Count German vs English function words; ties keep ``last``."""
    words = re.findall(r"[a-zäöüß]+", message.lower())
    de = sum(1 for w in words if w in DE_WORDS or _UMLAUT_WORD.search(w) is not None)
    en = sum(1 for w in words if w in EN_WORDS)
    if de > en:
        return "de"
    if en > de:
        return "en"
    return last


def find_many(
    words: Iterable[str], concepts: Mapping[str, Mapping[str, object]]
) -> list[str | None]:
    """Batch-friendly lookup sharing one compiled index."""
    idx = build_topic_index(concepts)
    return [find(word, concepts, index=idx) for word in words]
