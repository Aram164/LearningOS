"""Pure word matching, plural/umlaut folding, topic/lecture recognition and language detection."""

from __future__ import annotations

import collections
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from functools import cached_property, lru_cache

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

DE_WORDS: frozenset[str] = frozenset(
    {
        "der",
        "die",
        "das",
        "und",
        "ist",
        "ich",
        "mir",
        "mich",
        "nicht",
        "wie",
        "warum",
        "wieso",
        "wozu",
        "was",
        "wo",
        "ein",
        "eine",
        "einen",
        "einem",
        "einer",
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
        "nochmal",
        "kann",
        "steht",
        "im",
        "diese",
        "dieser",
        "dieses",
        "diesen",
        "diesem",
        "mein",
        "meine",
        "meinen",
        "meiner",
        "meinem",
        "bitte",
        "merk",
        "merke",
        "speicher",
        "speichere",
        "notier",
        "notiere",
        "behalte",
        "mach",
        "mache",
        "nimm",
        "hol",
        "hole",
        "wirf",
        "verwirf",
        "zeig",
        "zeige",
        "lass",
        "aufgabe",
        "aufgaben",
        "verbindung",
        "verbindungen",
        "hinweis",
        "tipp",
        "raus",
        "weg",
        "fremde",
        "falsche",
        "richtig",
        "falsch",
        "verstehe",
        "verstanden",
        "hier",
        "schon",
        "aber",
        "oder",
        "weil",
        "wenn",
        "dann",
        "heute",
        "gestern",
        "weiter",
        "fertig",
        "stimmt",
        "genau",
        "kurz",
        "einfach",
        "welche",
        "welcher",
        "welches",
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


@lru_cache(maxsize=4096)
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
    """Name tables for active concepts, and whole-word patterns once they are needed."""

    concepts: dict[str, tuple[str, str | None, list[str]]]
    strong_names: dict[str, list[tuple[str, bool]]]

    @cached_property
    def patterns(self) -> dict[str, list[tuple[str, bool, re.Pattern[str]]]]:
        """Compiled only for a search in text; a name spelled as stored needs none."""
        return {
            cid: [(word, guarded, pattern(word)) for word, guarded in ordered]
            for cid, ordered in self.strong_names.items()
        }


def build_topic_index(
    concepts: Mapping[str, Mapping[str, object]],
) -> TopicNameIndex:
    """Build a reusable index over active (non-deprecated) concepts."""
    parsed_names: dict[str, tuple[str, str | None, list[str]]] = {}
    strong_names: dict[str, list[tuple[str, bool]]] = {}
    for cid, concept in concepts.items():
        if concept.get("deprecated"):
            continue
        parsed_names[cid] = names(concept)
        strong_names[cid] = sorted(
            strong(concept).items(), key=lambda pair: (-len(pair[0]), pair[0]))
    return TopicNameIndex(concepts=parsed_names, strong_names=strong_names)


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
    tiers: tuple[Callable[[], list[str]], ...] = (
        lambda: [
            cid
            for cid, (label, _, _) in idx.concepts.items()
            if folded in (fold(label), fold(cid.removeprefix("concept-")))
        ],
        lambda: [
            cid
            for cid, (_, _, aliases) in idx.concepts.items()
            if folded in {fold(alias) for alias in aliases}
        ],
        lambda: [
            cid
            for cid, entries in idx.strong_names.items()
            if folded in {fold(entry) for entry, _ in entries}
        ],
        lambda: [
            cid
            for cid, pats in idx.patterns.items()
            if any(pat.fullmatch(plain) for _, _, pat in pats)
        ],
    )
    for tier in tiers:
        hit = tier()
        if len(hit) == 1:
            return hit[0]
    return None


#: How much each sign counts and where it begins to say something. Measured on 622 stored
#: names, each hidden once: the right topic is among the first eight in 87 %.
SPELLED_ALIKE, SAME_PAGES = (1.0, 0.2), (1.5, 0.02)
NEAREST = 8


def _threes(name: str) -> collections.Counter[str]:
    """Groups of three letters, so that endings and German compounds still look alike."""
    text = f"  {fold(name)} "
    return collections.Counter(text[at : at + 3] for at in range(len(text) - 2))


def nearest(
    names_asked: Iterable[str],
    index: TopicNameIndex,
    same_pages: Mapping[str, float] | None = None,
) -> list[str]:
    """Topics that names nobody stored may stand for, best first.

    They are spelled alike, or they stand on the same pages (``same_pages``: 0 to 1).
    """
    asked = [_threes(name) for name in names_asked]
    alike: dict[str, float] = {}
    for cid, (label, _, aliases) in index.concepts.items():
        for have in map(_threes, (label, *aliases)):
            for want in asked:
                value = 2 * (want & have).total() / (want.total() + have.total())
                alike[cid] = max(value, alike.get(cid, 0.0))
    score: collections.Counter[str] = collections.Counter()
    for (weight, least), sign in ((SPELLED_ALIKE, alike), (SAME_PAGES, same_pages or {})):
        for place, (_, cid) in enumerate(sorted((-v, cid) for cid, v in sign.items() if v > least)):
            score[cid] += weight / (5 + place)  # type: ignore[assignment]
    return [cid for cid, _ in sorted(score.items(), key=lambda row: (-row[1], row[0]))[:NEAREST]]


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
    words: str,
    units: Mapping[str, Mapping[str, object]],
    open_unit: str | None = None,
) -> str | None:
    """Return the one lecture named in ``words``, or ``None`` if zero or several."""
    found = {uid for uid in units if re.search(rf"(?<![\w-]){re.escape(uid)}(?![\w-])", words)}
    lectures, asked = _lecture_table(units)
    if asked is not None:
        here = next((c for (c, _), u in lectures.items() if u == open_unit), None)
        own_words = (
            ("kap", "chapter", "ch")
            if here in ("analysis", "icop")
            else ("vorlesung", "lecture", "vl")
        )
        for match in asked.finditer(words):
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
