"""The text of one PDF page, put together from where its signs stand on the paper.

The one text of LearningOS: search finds it, agents read it, quotes are checked on it.

* Signs on one baseline become words; a space is a real distance, not a guess.
* Smaller raised and lowered signs become ``^`` and ``_``, a line with text closely above
  and below ``\\frac{…}{…}``, a root sign with its line ``\\sqrt{…}``, a line over a letter
  ``\\overline{…}``, small text over and under a large sign its limits.
* A word broken at the end of a line is put together again.
* A sign nobody can name is ``⍰`` (``font_signs``). ``doubts`` says when to look at the picture.

No model and no other program is used (ADR-026), and nothing depends on time or machine:
the same page always gives the same text.
"""

from __future__ import annotations

import math
import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from learning_os.store.materials.font_signs import UNKNOWN
from learning_os.store.materials.page_signs import Rule, Sheet, Sign, page_sheets

if TYPE_CHECKING:
    from pypdf import PdfReader

#: Changing what a page reads like changes this name: caches and indexes are then due again.
READER = "page-text-1"

_BIG = frozenset("∑∏∫⋃⋂⨁⨂∐∮")
_ALONE = _BIG | {"√"}
#: Signs that begin an exponent such as −1.
_SIGNED = frozenset("−+±-")
#: The middle of a bracket of a TeX font stands a quarter of the size above the baseline.
_AXIS = 0.25
_PAIRS = {"(": ")", "[": "]", "{": "}", "⟨": "⟩", "⌊": "⌋", "⌈": "⌉"}
#: ``= arg max`` at the end of a piece: the word gets a piece of its own, for the text under it.
_WORD_AT_END = re.compile(r"(?:.*[^A-Za-z])?((?:arg ?|lim ?)?(?:max|min|sup|inf)(?:imize)?|lim) ?")
#: Small text stands over these: ``=^!``, ``∼^{iid}``, ``→^{n→∞}``.
_RELATIONS = frozenset("=→←↔⇒⇔≤≥<>∼≈≅≡⊢≃")
_ACCENTS = {"¯": "\u0304", "\u20d7": "\u20d7", "¨": "\u0308", "´": "\u0301", "`": "\u0300",
            "ˆ": "\u0302", "˜": "\u0303", "˚": "\u030a", "ˇ": "\u030c", "¸": "\u0327", "˙": "\u0307", "˘": "\u0306",
            "\u0305": "\u0304", **{mark: mark for mark in "\u0300\u0301\u0302\u0303\u0304\u0306\u0307\u0308\u030a\u030c"}}
#: Drawn across the sign of a relation they negate it.
_STROKES = frozenset("\u0338/\u2044\u2215")
#: Height of one shelf of pieces, in points; only neighbouring shelves are compared.
_SHELF = 12.0


class _Piece:
    """Signs that belong together: a word, a number, or a finished part of a formula."""

    __slots__ = ("bottom", "gone", "hangs", "kind", "order", "signs", "size", "string", "tall", "text", "top", "x0", "x1", "y")

    def __init__(self, x0: float, x1: float, y: float, size: float, text: str, order: float, *,
                 kind: str = "text", hangs: bool = False, top: float | None = None,
                 bottom: float | None = None, signs: list[Sign] | None = None) -> None:
        self.x0, self.x1, self.y, self.size, self.text, self.order = x0, x1, y, size, text, order
        self.kind, self.hangs, self.gone, self.string = kind, hangs, False, -1
        self.top = y + 0.75 * size if top is None else top
        self.bottom = y - 0.22 * size if bottom is None else bottom
        self.signs = signs or []
        self.tall = False

    @property
    def glyphs(self) -> str:
        """The signs of this run, before the final prose is assembled."""
        return self.text

    @property
    def middle(self) -> float:
        return (self.x0 + self.x1) / 2


class _Shelves:
    """The living pieces of a page by height, so that a line meets only its neighbours."""

    def __init__(self, pieces: Iterable[_Piece]) -> None:
        self._rows: defaultdict[int, list[_Piece]] = defaultdict(list)
        for piece in pieces:
            self.add(piece)

    def add(self, piece: _Piece) -> None:
        self._rows[int(piece.y // _SHELF)].append(piece)

    def move(self, piece: _Piece, y: float) -> None:
        self._rows[int(piece.y // _SHELF)].remove(piece)
        piece.y = y
        self.add(piece)

    def between(self, low: float, high: float) -> list[_Piece]:
        return [piece for row in range(int(low // _SHELF), int(high // _SHELF) + 1)
                for piece in self._rows.get(row, ()) if not piece.gone and low <= piece.y <= high]


def _span(pieces: Sequence[_Piece]) -> tuple[float, float, float, float]:
    return (min(p.x0 for p in pieces), max(p.x1 for p in pieces),
            max(p.top for p in pieces), min(p.bottom for p in pieces))


def _put_accents(signs: list[Sign]) -> list[Sign]:
    """TeX draws an umlaut as a sign of its own over the letter; put it on that letter."""
    out: list[Sign | None] = list(signs)
    for at, mark in enumerate(signs):
        if mark.text not in _ACCENTS:
            continue
        centre, best = (mark.x0 + mark.x1) / 2, None
        for near in range(max(0, at - 6), min(len(signs), at + 7)):
            letter = out[near]
            if letter is None or near == at or len(letter.text) != 1 or not letter.text.isalpha():
                continue
            away = abs((letter.x0 + letter.x1) / 2 - centre)
            if (away < 0.3 * mark.size and -0.15 * mark.size < mark.y - letter.y < 0.6 * mark.size
                    and abs(letter.size - mark.size) <= 0.2 * mark.size and (best is None or away < best[0])):
                best = (away, near, letter)
        if best is not None:
            _, near, letter = best
            whole = unicodedata.normalize("NFC", letter.text.replace("ı", "i") + _ACCENTS[mark.text])
            out[near] = letter._replace(text=whole)
            out[at] = None
    return [sign for sign in out if sign is not None]


def _put_strokes(signs: list[Sign]) -> list[Sign]:
    """One sign for what the page shows as one: a stroke across ``=`` is ``≠``, a tall bar is one bar."""
    out: list[Sign | None] = list(signs)
    for at, mark in enumerate(signs):
        if mark.text in "|‖" and at and signs[at - 1].text == mark.text:
            above = signs[at - 1]
            if abs(above.x0 - mark.x0) < 0.05 * mark.size and 0.2 < abs(above.y - mark.y) / mark.size < 1.4:
                out[at] = None
        if mark.text not in _STROKES:
            continue
        for near in (at + 1, at - 1, at + 2, at - 2):
            crossed = out[near] if 0 <= near < len(out) else None
            if crossed is None or len(crossed.text) != 1 or crossed.text.isalnum():
                continue
            whole = unicodedata.normalize("NFC", crossed.text + "\u0338")
            centre = (mark.x0 + mark.x1) / 2 if mark.x1 - mark.x0 > 0.1 * mark.size else mark.x0 + 0.39 * mark.size
            if (len(whole) == 1 and abs(mark.y - crossed.y) < 0.3 * mark.size
                    and abs((crossed.x0 + crossed.x1) / 2 - centre) < 0.25 * mark.size):
                out[near], out[at] = crossed._replace(text=whole), None
                break
    return [sign for sign in out if sign is not None]


def _put_boxes(signs: list[Sign]) -> list[Sign]:
    """The box at the end of a proof is drawn from ⊓ and ⊔ in one place."""
    out: list[Sign] = []
    for sign in signs:
        if out and {sign.text, out[-1].text} == {"⊓", "⊔"} and abs(sign.x0 - out[-1].x0) < 0.15 * sign.size:
            out[-1] = out[-1]._replace(text="□")
        else:
            out.append(sign)
    return out


def _put_circles(signs: list[Sign]) -> list[Sign]:
    """A number or a letter in a circle: ``(1)``, ``©``."""
    out = list(signs)
    for at, ring in enumerate(signs):
        if ring.text not in "○◯" or not ring.text:
            continue
        held = [k for k in range(max(0, at - 3), min(len(signs), at + 4)) if signs[k].text.isalnum()
                and ring.x0 < (signs[k].x0 + signs[k].x1) / 2 < ring.x1 and abs(signs[k].y - ring.y) < 0.6 * ring.size]
        if not 0 < len(held) < 3:
            continue
        text = "".join(signs[k].text for k in held)
        first = signs[held[0]]
        out[held[0]] = first._replace(text={"c": "©", "C": "©", "R": "®"}.get(text, f"({text})"), x0=ring.x0, x1=ring.x1)
        for k in (at, *held[1:]):
            out[k] = out[k]._replace(text="")
    return [sign for sign in out if sign.text]


def _put_dots(signs: list[Sign]) -> list[Sign]:
    """Three points under each other are ``⋮``, three down a slope ``⋱``."""
    out: list[Sign | None] = list(signs)
    for at, (a, b, c) in enumerate(zip(signs, signs[1:], signs[2:], strict=False)):
        if not (a.text == b.text == c.text == "." and out[at]):
            continue
        size = a.size
        right, down = (b.x0 - a.x0) / size, abs(a.y - b.y) / size
        if (0.2 < down < 0.6 and abs(abs(b.y - c.y) / size - down) < 0.05 and abs((c.x0 - b.x0) / size - right) < 0.05
                and (abs(right) < 0.05 or 0.2 < right < 0.7)):
            slope = "⋮" if abs(right) < 0.05 else "⋱" if a.y > b.y else "⋰"
            out[at] = a._replace(text=slope, x1=max(a.x1, c.x1), y=min(a.y, c.y))
            out[at + 1] = out[at + 2] = None
    return [sign for sign in out if sign is not None]


def _even_sizes(signs: list[Sign]) -> list[Sign]:
    """A minus or plus from a font with larger numbers takes the size of the small sign beside it."""
    out = list(signs)
    for at, (sign, after) in enumerate(pairwise(signs)):
        if (sign.text in _SIGNED and after.size < 0.9 * sign.size and abs(sign.y - after.y) < 0.03 * sign.size
                and -0.2 * sign.size < after.x0 - sign.x1 < 0.3 * sign.size):
            out[at] = sign._replace(size=after.size)
    return out


def _pieces(signs: list[Sign], rules: Sequence[Rule]) -> list[_Piece]:
    """Signs beside each other on one baseline; the end of a line over or under them parts them."""
    ends: defaultdict[int, list[tuple[float, float]]] = defaultdict(list)
    for rule in rules:
        row = int(rule.y // _SHELF)
        ends[row] += [(rule.x0, rule.y), (rule.x1, rule.y)]

    def parted(left: float, sign: Sign) -> bool:
        slack, low, high = 0.12 * sign.size, sign.y - 0.3 * sign.size, sign.y + 1.1 * sign.size
        return any(left - slack <= x <= sign.x0 + slack and low < y < high
                   for row in range(int(low // _SHELF), int(high // _SHELF) + 1)
                   for x, y in ends.get(row, ()))

    places: defaultdict[int, list[tuple[float, float, float]]] = defaultdict(list)
    for sign in signs:
        if sign.text.strip():
            places[int(sign.y // _SHELF)].append(((sign.x0 + sign.x1) / 2, sign.y, sign.size))
    for held in places.values():
        held.sort()

    def filled(left: float, sign: Sign) -> bool:
        """Whether a sign written at another time stands in the gap before this one."""
        if sign.x0 - left < 0.15 * sign.size:
            return False
        low, high = sign.y - 0.45 * sign.size, sign.y + 0.75 * sign.size
        for row in range(int(low // _SHELF), int(high // _SHELF) + 1):
            held = places.get(row, [])
            for x, y, _ in held[bisect_right(held, (left, math.inf)):]:
                if x >= sign.x0:
                    break
                if low < y < high:
                    return True
        return False

    def topped(sign: Sign) -> bool:
        """Whether small text stands right over the sign of a relation."""
        if sign.text not in _RELATIONS:
            return False
        middle, size = (sign.x0 + sign.x1) / 2, sign.size
        low, high = sign.y + 0.42 * size, sign.y + 1.15 * size
        return any(abs(x - middle) < 0.3 * size and low < y < high and small < 0.82 * size
                   for row in range(int(low // _SHELF), int(high // _SHELF) + 1)
                   for x, y, small in places.get(row, ()))

    out: list[_Piece] = []
    alone = False
    for order, sign in enumerate(signs):
        last, size = (out[-1] if out else None), sign.size
        before, alone = alone, topped(sign)
        gap = sign.x0 - last.x1 if last else 0.0
        if sign.high - sign.low > 1.15 * size:
            y = (sign.low + sign.high) / 2 - _AXIS * size
            out.append(_Piece(sign.x0, sign.x1, y, size, sign.text, order, top=sign.high, bottom=sign.low, signs=[sign]))
            out[-1].tall, out[-1].string = True, sign.string
            continue
        if not sign.text.strip():
            if last and abs(last.y - sign.y) < 0.1 * size + 0.01 and -0.3 * size < gap < 0.6 * size:
                last.text = last.text.rstrip() + " "
                last.x1 = max(last.x1, sign.x1)
            continue
        if (last and not last.tall and not sign.hangs and not last.hangs and abs(last.y - sign.y) < 0.03 * size + 0.02
                and abs(last.size - size) < 0.06 * size and -0.25 * size < gap < 1.2 * size
                and not before and not alone and sign.text not in _ALONE and last.text.strip() not in _ALONE
                and not (last.string != sign.string and _word_at_end(last.text))
                and not parted(last.x1, sign) and not filled(last.signs[-1].x1, sign)):
            if gap > 0.11 * size and not last.glyphs.endswith(" "):
                last.text += " "
            last.text += sign.text
            last.x1 = max(last.x1, sign.x1)
            last.signs.append(sign)
        else:
            out.append(_Piece(sign.x0, sign.x1, sign.y, size, sign.text, order,
                              hangs=sign.hangs, signs=[sign]))
        out[-1].string = sign.string
    return [part for piece in out for part in _word_apart(piece)]


def _word_at_end(run: str) -> re.Match[str] | None:
    return _WORD_AT_END.fullmatch(run) if run.rstrip()[-1:] in "xnpfme" else None


def _word_apart(piece: _Piece) -> list[_Piece]:
    """``P = arg max`` becomes ``P =`` and ``arg max``."""
    found = _word_at_end(piece.text)
    if found is None or not found.start(1):
        return [piece]
    letters, at = len(found[1].replace(" ", "")), len(piece.signs)
    while letters > 0 and at > 0:
        at -= 1
        letters -= len(piece.signs[at].text.strip())
    if letters or not at:
        return [piece]
    word = _Piece(piece.signs[at].x0, piece.x1, piece.y, piece.size, piece.text[found.start(1):],
                  piece.order + 0.5, hangs=piece.hangs, signs=piece.signs[at:])
    piece.text, piece.signs, piece.x1 = piece.text[:found.start(1)], piece.signs[:at], piece.signs[at - 1].x1
    return [piece, word]


def _script(mark: str, text: str) -> str:
    """``^2`` and ``_i`` for one sign, ``^{n+1}`` for more."""
    text = text.strip()
    return f"{mark}{text}" if len(text) == 1 else f"{mark}{{{text}}}"


def _flow(pieces: Iterable[_Piece]) -> str:
    """The pieces of one line from left to right, with what stands raised and lowered."""
    row = sorted(pieces, key=lambda p: (p.x0, -p.size))
    if not row:
        return ""
    # Every open level is [its piece, its mark, its text so far].
    levels: list[tuple[_Piece, str, list[str]]] = [(row[0], "", [row[0].text])]
    last = row[0]

    def close() -> None:
        _, mark, parts = levels.pop()
        levels[-1][2].append(_script(mark, "".join(parts)))

    for piece in row[1:]:
        gap = piece.x0 - last.x1
        while True:
            base, _, parts = levels[-1]
            rise = (piece.y - base.y) / base.size
            smaller = piece.size <= 0.88 * base.size
            # The smallest size has no smaller one: inside an exponent x_1 is only a little lower.
            deeper = (len(levels) > 1 and piece.size < 1.06 * base.size and gap < 0.3 * base.size
                      and (0.2 < rise < 0.5 or -0.35 < rise < -0.1) and piece.kind == "text"
                      and not any(abs(piece.y - outer.y) < 0.12 * outer.size and piece.size > 0.88 * outer.size
                                  for outer, _, _ in levels))
            above, under = (base.top - base.y) / base.size + 0.35, (base.bottom - base.y) / base.size - 0.5
            # Small words further along the line, a label or a second column, belong to no sign.
            apart = gap > 0.8 * base.size and abs(rise) < 0.17
            if (((smaller and (0.12 < rise < max(1.1, above) or min(-0.8, under) < rise < -0.06)) or deeper)
                    and not base.hangs and not apart):
                if gap < 0.5 * base.size:
                    parts[-1] = parts[-1].rstrip()
                levels.append((piece, "^" if rise > 0 else "_", [piece.text]))
                break
            level = abs(piece.y - base.y) < 0.12 * base.size and abs(piece.size - base.size) < 0.15 * base.size
            if len(levels) > 1 and not (level and piece.kind != "root"):
                close()
                continue
            if gap > 0.17 * max(piece.size, base.size) and not parts[-1].endswith(" "):
                parts.append(" ")
            parts.append(piece.text)
            levels[-1] = (piece, levels[-1][1], parts)
            break
        if piece.x1 > last.x1:
            last = piece
    while len(levels) > 1:
        close()
    return re.sub(r" +", " ", "".join(levels[0][2])).strip()


def _by_column(row: list[_Piece], gaps: list[float]) -> list[list[_Piece]]:
    """The pieces of a row in the columns of a matrix; words with a wide gap may have joined two cells."""
    cells: list[list[_Piece]] = [[] for _ in range(len(gaps) + 1)]
    for piece in row:
        parts: defaultdict[int, list[Sign]] = defaultdict(list)
        for sign in piece.signs:
            parts[bisect_right(gaps, (sign.x0 + sign.x1) / 2)].append(sign)
        if len(parts) < 2 or "".join(s.text for s in piece.signs).replace(" ", "") != piece.text.replace(" ", ""):
            cells[bisect_right(gaps, piece.middle)].append(piece)
            continue
        for column, signs in parts.items():
            cells[column] += _pieces(signs, ())
    return cells


class _Page:
    """One sheet on its way from signs to lines."""

    def __init__(self, sheet: Sheet) -> None:
        rules = sheet.rules
        self.pieces = _pieces(_even_sizes(_put_dots(_put_circles(_put_boxes(_put_strokes(_put_accents(sheet.signs)))))), rules)
        sizes: Counter[float] = Counter()
        for piece in self.pieces:
            sizes[round(piece.size, 1)] += len(piece.text)
        self.body = max(sizes, key=lambda size: (sizes[size], size)) if sizes else 1.0
        left, right = (_span(self.pieces)[:2] if self.pieces else (0.0, 0.0))
        self.rules = [rule for rule in rules if 0.25 * self.body < rule.x1 - rule.x0 <= 0.55 * (right - left)]
        self.largest = max((piece.size for piece in self.pieces), default=1.0)
        self.shelves = _Shelves(self.pieces)
        #: Whether a part of a formula found no place; known after text().
        self.torn = False
        for piece in self.pieces:
            if piece.text.strip() in _BIG and not piece.hangs:
                self._fit(piece)
        for piece in self.pieces:
            if (text := piece.text.strip()) and set(text) == {"′"}:
                self._raise(piece)
            elif text == "”":
                self._open_quote(piece)

    def _fit(self, sign: _Piece) -> None:
        """A sum written larger than its formula counts as large as the signs beside it."""
        size = sign.size
        beside = [p for p in self._near(sign.y, 0.35 * size, 0.6 * size)
                  if p is not sign and p.text.strip() not in _BIG and max(p.x0 - sign.x1, sign.x0 - p.x1) < 1.5 * size
                  and abs(p.y + _AXIS * p.size - sign.y - _AXIS * size) < 0.35 * size]
        main = max(beside, key=lambda p: p.size, default=None)
        if main and main.size < size / 1.15:
            sign.size = main.size
            self.shelves.move(sign, main.y)

    def _raise(self, stroke: _Piece) -> None:
        """f′ stays f′ where the stroke is as large as its letter."""
        size = stroke.size
        beside = [p for p in self._near(stroke.y, 0.75 * size, -0.1 * size)
                  if "′" not in p.glyphs and -0.3 * size < stroke.x0 - p.x1 < 0.4 * size]
        if beside:
            stroke.size = min(size, 0.7 * max(p.size for p in beside))

    def _open_quote(self, quote: _Piece) -> None:
        """„ is often drawn as ” on a lower line."""
        size = quote.size
        behind = [p for p in self._near(quote.y, -0.4 * size, 0.8 * size)
                  if p.size > 0.8 * size and -0.1 * size < p.x0 - quote.x1 < 0.4 * size]
        if behind:
            quote.text = "„"
            quote.top, quote.bottom = behind[0].top, behind[0].bottom
            self.shelves.move(quote, behind[0].y)

    def _near(self, y: float, below: float, above: float) -> list[_Piece]:
        return self.shelves.between(y - below, y + above)

    def _merge(self, parts: Sequence[_Piece], whole: _Piece | None = None) -> None:
        for part in parts:
            part.gone = True
        if whole is not None:
            self.pieces.append(whole)
            self.shelves.add(whole)

    def _grow(self, part: list[_Piece], fits: Callable[[_Piece, float, float], bool]) -> list[_Piece]:
        """Add pieces beside ``part`` until none fits any more."""
        y, size = part[0].y, max(p.size for p in part)
        while True:
            left, right, _, _ = _span(part)
            more = [p for p in self._near(y, size, size) if p not in part and fits(p, left, right)]
            if not more:
                return part
            part += more

    def hanging(self) -> None:
        """Large signs that hang from their baseline, whatever their font is called."""
        for piece in self.pieces:
            if piece.hangs or piece.text.strip() not in _BIG | {"⏐", "√"}:
                continue
            size = piece.size
            beside = [q for q in self._near(piece.y, 2.1 * size, 0.15 * size)
                      if q is not piece and q.size >= 0.85 * size
                      and min(abs(q.x0 - piece.x1), abs(piece.x0 - q.x1)) < 1.6 * size]
            piece.hangs = (not any(abs(q.y - piece.y) < 0.15 * size for q in beside)
                           and any(q.y < piece.y - 0.35 * size for q in beside))

    def limits(self) -> None:
        """Small text centred over and under ∑, max, lim and their like."""
        signs = [p for p in self.pieces if p.text.strip() in _BIG | _RELATIONS or _word_at_end(p.text)]
        for sign in signs:
            if sign.gone:
                continue
            size = sign.size
            beside = [q for q in signs if q is not sign and abs(q.y - sign.y) < 0.3 * size]
            left = max(((q.x1 + sign.x0) / 2 for q in beside if q.x1 <= sign.x0 + 0.1 * size), default=-1e9)
            right = min(((q.x0 + sign.x1) / 2 for q in beside if q.x0 >= sign.x1 - 0.1 * size), default=1e9)
            level = sign.y + 0.25 * size - (0.9 * size if sign.hangs else 0.0)
            relation = sign.text.strip() in _RELATIONS
            nearest = 0.15 if relation else 0.35

            def small(p: _Piece, sign: _Piece = sign, size: float = size,
                      left: float = left, right: float = right) -> bool:
                return p is not sign and p.size <= 0.85 * size and left < p.middle < right

            others = [q.y + 0.25 * q.size - (0.9 * q.size if q.hangs else 0.0) for q in signs
                      if q is not sign and not q.gone and abs(q.middle - sign.middle) < 2 * size]
            others = [other for other in others if abs(other - level) > 0.6 * size]
            around = [p for p in self._near(level, 2.3 * size, 2.3 * size)
                      if small(p) and abs(p.y - level) > nearest * size
                      and not (relation and not 0 < p.y - level < 0.9 * size)
                      and not any(abs(p.y + 0.25 * p.size - other) < abs(p.y + 0.25 * p.size - level) for other in others)
                      and not self._in_fraction(p, sign) and not self._index(p, sign)
                      and p.x0 < sign.x1 + 0.3 * size and p.x1 > sign.x0 - 0.3 * size
                      and abs(p.middle - sign.middle) < max(0.9 * size, (p.x1 - p.x0) / 2)]
            for mark, part in (("^", [p for p in around if p.y > level]),
                               ("_", [p for p in around if p.y < level])):
                if not part:
                    continue
                y = sorted(p.y for p in part)[len(part) // 2]
                part = [p for p in part if abs(p.y - y) < 0.8 * p.size]
                if not part:
                    continue
                part = self._grow(part, lambda p, a, b, y=y, small=small, sign=sign: (  # type: ignore[misc]
                    small(p) and abs(p.y - y) < 0.6 * p.size
                    and -0.3 * p.size < max(p.x0 - b, a - p.x1) < 0.6 * p.size
                    and not self._in_fraction(p, sign)))
                sign.text = sign.text.rstrip() + _script(mark, _flow(part))
                self._merge(part)

    def _index(self, piece: _Piece, sign: _Piece) -> bool:
        """Whether this small piece is the index or the exponent of a sign right before it."""
        return any(q is not sign and q.size >= 1.2 * piece.size and -0.25 * piece.size < piece.x0 - q.x1 < 0.35 * piece.size
                   and -0.4 * q.size < piece.y - q.y < 0.5 * q.size
                   for q in self._near(piece.y, 0.5 * self.body, 0.4 * self.body))

    def _in_fraction(self, piece: _Piece, sign: _Piece) -> bool:
        """Whether a line of a fraction beside the sign stands over or under this piece."""
        slack = 0.2 * sign.size
        return any((rule.x1 < sign.x0 + slack or rule.x0 > sign.x1 - slack) and self._inside(piece, rule)
                   and -1.3 * piece.size < rule.y - piece.y < 1.3 * piece.size for rule in self.rules)

    def level_out(self) -> None:
        """Bring hanging signs to the baseline of the text beside them."""
        for piece in self.pieces:
            if piece.gone or not piece.hangs or "√" in piece.glyphs:
                continue
            size = piece.size
            # ∑ is at most 1.4 sizes tall and stands in the middle of its line; ∫ and brackets grow.
            deepest = 1.15 if piece.text[:1] in _BIG - {"∫", "∮"} else 2.1
            beside = [q for q in self._near(piece.y, deepest * size, -0.35 * size)
                      if not q.hangs and q.size >= 0.85 * size
                      and min(abs(q.x0 - piece.x1), abs(piece.x0 - q.x1)) < 1.6 * size]
            nearest = min(beside, default=None,
                          key=lambda q: min(abs(q.x0 - piece.x1), abs(piece.x0 - q.x1)))  # noqa: B023
            if not piece.tall:
                broad = (piece.x1 - piece.x0) / size
                deep = (2.2 if broad > 0.52 else 1.1) if piece.text[:1] in "∫∮" else 1.4 if broad > 1.08 else 1.0
                piece.top, piece.bottom = piece.y, piece.y - deep * size
            self.shelves.move(piece, nearest.y if nearest else piece.y - 0.95 * size)
            piece.hangs = False

    def integrals(self) -> None:
        for sign in [p for p in self.pieces if not p.gone and p.glyphs.startswith("∫")]:
            size = sign.size
            beside = [p for p in self._near(sign.y, 1.7 * size, 1.7 * size)
                      if p is not sign and p.size <= 0.85 * size and abs(p.y - sign.y) > 0.25 * size
                      and -0.9 * size < p.x0 - sign.x1 < size]
            for mark, part in (("^", [p for p in beside if p.y > sign.y]),
                               ("_", [p for p in beside if p.y < sign.y])):
                if not part:
                    continue
                first = min(part, key=lambda p: p.x0)
                part = [p for p in part if abs(p.y - first.y) < 0.45 * first.size]
                part = self._grow(part, lambda p, a, b, sign=sign, first=first, size=size: (  # type: ignore[misc]
                    p is not sign and p.size <= 0.85 * size and abs(p.y - first.y) < 0.45 * first.size
                    and -0.1 * p.size < p.x0 - b < 0.3 * p.size))
                sign.text = sign.text.rstrip() + _script(mark, _flow(part))
                sign.x1 = max(sign.x1, min(_span(part)[1], sign.x1 + 1.5 * size))
                self._merge(part)

    def lines(self) -> None:
        """Roots, fractions and lines over letters; short lines first, so inner parts come first."""
        self.matrices(plain=True)
        roots = [p for p in self.pieces if p.tall and "√" in p.glyphs]
        for rule in self.rules:
            deep = max((rule.y - p.bottom for p in roots if self._over(p, rule)), default=0.0)
            around = self._near(rule.y, max(2.2 * self.largest, deep), 1.75 * self.largest)
            if around and not self._root(rule, around):
                self._fraction(rule, around) or self._overline(rule, around)

    def _inside(self, piece: _Piece, rule: Rule) -> bool:
        slack = 0.22 * self.body
        return piece.x0 >= rule.x0 - slack and piece.x1 <= rule.x1 + slack

    def _over(self, sign: _Piece, rule: Rule) -> bool:
        """Whether a line goes on from the upper end of this root sign."""
        high = abs(sign.top - rule.y) < 0.3 * sign.size if sign.tall else -0.3 * sign.size < rule.y - sign.y < 1.3 * sign.size
        return high and abs(sign.x1 - rule.x0) < 0.25 * sign.size + 0.6

    def _root(self, rule: Rule, around: list[_Piece]) -> bool:
        sign = next((p for p in around if "√" in p.glyphs and self._over(p, rule)), None)
        if sign is None:
            return False
        floor = min(rule.y - 2.2 * self.body, sign.bottom if sign.tall else rule.y)
        under = [p for p in around if p is not sign and floor < p.y < rule.y
                 and p.top <= rule.y + 0.5 * p.size and self._inside(p, rule)]
        degree = [p for p in around if p is not sign and p not in under and p.size < 0.75 * sign.size
                  and sign.x0 - 0.7 * sign.size < p.middle < sign.x1 and p.x1 > sign.x0 + 0.12 * sign.size
                  and rule.y - sign.size < p.y < rule.y + 0.3 * sign.size]
        if under:
            highest = max(p.y for p in under)
            under = [p for p in under if p.y > highest - 0.75 * self.body]
            big = max(under, key=lambda p: p.size)
            which = f"[{_flow(degree)}]" if degree else ""
            whole = _Piece(sign.x0, rule.x1, big.y, big.size, f"\\sqrt{which}{{{_flow(under)}}}", sign.order,
                           kind="root", top=rule.y, bottom=_span(under)[3])
            self._merge([sign, *under, *degree], whole)
        return True

    def _fraction(self, rule: Rule, around: list[_Piece]) -> bool:
        y, width = rule.y, rule.x1 - rule.x0
        inside = [p for p in around if self._inside(p, rule)]
        up = [p for p in inside if y + 0.02 * p.size < p.y < y + 1.75 * p.size and p.bottom > y - 0.35 * p.size]
        down = [p for p in inside if p not in up and y - 1.6 * p.size < p.y < y - 0.3 * p.size
                and p.top < y + 0.35 * p.size]
        if not up or not down:
            return False
        low = min(up, key=lambda p: p.y)
        low = max((p for p in up if p.y < low.y + 0.45 * p.size), key=lambda p: p.size)
        up = [p for p in up if low.y - 0.5 * low.size <= p.y < low.y + 0.8 * low.size and p.size <= 1.2 * low.size]
        high = max(down, key=lambda p: p.y)
        high = max((p for p in down if p.y > high.y - max(0.75 * high.size, 0.7 * p.size)), key=lambda p: p.size)
        down = [p for p in down if high.y - 0.6 * high.size < p.y <= high.y + 0.75 * high.size
                and p.size <= 1.2 * high.size]
        above, below = _flow(up), _flow(down)
        a, b, top, _ = _span(up)
        c, d, _, bottom = _span(down)
        size = max(p.size for p in (*up, *down))
        # The line of a fraction is as long as its wider half; a longer one is a frame or a table.
        if width - max(b - a, d - c) > max(0.9 * size, 0.06 * width) or max(len(above), len(below)) > 160:
            return False
        full = size
        if size < 0.88 * self.body:
            beside = [p for p in self._near(y - 0.25 * self.body, 1.1 * self.body, 0.7 * self.body)
                      if p not in up and p not in down and p.size >= 0.85 * self.body
                      and -0.3 * self.body < max(p.x0 - rule.x1, rule.x0 - p.x1) < 1.6 * self.body]
            if any(abs(y - 0.25 * self.body - p.y) < 0.17 * self.body for p in beside):
                full = self.body
            elif beside:
                full = max(size, 0.7 * self.body)
            else:
                full = size / 0.7
        whole = _Piece(rule.x0, rule.x1, y - 0.25 * full, full, f"\\frac{{{above}}}{{{below}}}",
                       min(p.order for p in (*up, *down)), kind="fraction", top=top, bottom=bottom)
        self._merge([*up, *down], whole)
        return True

    def _overline(self, rule: Rule, around: list[_Piece]) -> bool:
        under = [p for p in around if 0.45 * p.size < rule.y - p.y < 1.15 * p.size and self._inside(p, rule)]
        if not under:
            return False
        left, right, _, _ = _span(under)
        size = max(p.size for p in under)
        if abs(left - rule.x0) > 0.25 * size or abs(right - rule.x1) > 0.25 * size or right - left > 12 * size:
            return False
        big = max(under, key=lambda p: p.size)
        whole = _Piece(left, right, big.y, big.size, f"\\overline{{{_flow(under)}}}",
                       min(p.order for p in under), top=rule.y, bottom=_span(under)[3])
        self._merge(under, whole)
        return True

    def matrices(self, plain: bool = False) -> None:
        """Rows between tall brackets, parted as in LaTeX: ``(1 & 2 \\\\ 3 & 4)``; ``plain`` ones hold no fraction."""
        tall = sorted((p for p in self.pieces if p.tall and not p.gone), key=lambda p: p.x0)
        for piece in tall:
            beside = [q for q in self._near(piece.y, 0.3 * piece.size, 0.3 * piece.size)
                      if not q.tall and q.size >= 0.85 * piece.size
                      and max(q.x0 - piece.x1, piece.x0 - q.x1) < 3 * piece.size]
            if beside:
                near = min(beside, key=lambda q: max(q.x0 - piece.x1, piece.x0 - q.x1))  # noqa: B023
                self.shelves.move(piece, near.y)
        waiting: list[_Piece] = []
        for piece in tall:
            sign, slack = piece.text.strip(), 0.3 * piece.size
            if sign in _PAIRS:
                waiting.append(piece)
                continue
            first = next((p for p in reversed(waiting) if _PAIRS[p.text.strip()] == sign
                          and abs(p.top - piece.top) < slack and abs(p.bottom - piece.bottom) < slack), None)
            if first is not None:
                waiting.remove(first)
                if not plain or not any(first.x0 < rule.x0 and rule.x1 < piece.x1 and first.bottom < rule.y < first.top
                                        for rule in self.rules):
                    self._table(first, piece)
        for first in [] if plain else reversed(waiting):
            if first.text.strip() == "{":
                self._table(first, None)

    def _table(self, first: _Piece, last: _Piece | None) -> None:
        slack, right = 0.1 * first.size, last.x0 + 0.1 * last.size if last else math.inf
        inside = sorted((p for p in self._near(first.y, first.top - first.bottom, first.top - first.bottom)
                         if p is not first and p is not last and first.x1 - slack < p.middle < right
                         and first.bottom - slack < p.y + _AXIS * p.size < first.top + slack), key=lambda p: p.x0)
        if last is None:
            end = first.x1
            for at, piece in enumerate(inside):
                if piece.x0 - end > 4 * first.size:
                    del inside[at:]
                    break
                end = max(end, piece.x1)
        if not inside:
            return
        size = max(p.size for p in inside)
        rows: list[list[_Piece]] = []
        for piece in sorted((p for p in inside if p.size >= 0.8 * size), key=lambda p: -p.y):
            if rows and rows[-1][0].y - piece.y < 0.6 * size:
                rows[-1].append(piece)
            else:
                rows.append([piece])
        if len(rows) < 2:
            return
        for piece in inside:
            if piece.size < 0.8 * size:
                min(rows, key=lambda row: abs(piece.y - row[0].y - 0.1 * size)).append(piece)  # noqa: B023
        gaps, end = [], math.inf
        for x0, x1 in sorted(span for p in inside for span in ([(s.x0, s.x1) for s in p.signs] or [(p.x0, p.x1)])):
            if x0 - end > 0.45 * size:
                gaps.append((x0 + end) / 2)
            end = x1 if end == math.inf else max(end, x1)
        cells = [" & ".join(_flow(cell) for cell in _by_column(row, gaps)) for row in rows]
        text = first.text.strip() + " \\\\ ".join(cells) + (last.text.strip() if last else "")
        whole = _Piece(first.x0, last.x1 if last else max(p.x1 for p in inside), first.y, first.size, text, first.order,
                       kind="matrix", top=first.top, bottom=first.bottom)
        self._merge([first, *([last] if last else []), *inside], whole)

    def text(self) -> str:
        """Main signs first, smaller ones to the nearest sign on their left, line after line."""
        rows: list[tuple[_Piece, list[_Piece]]] = []
        for piece in sorted((p for p in self.pieces if not p.gone), key=lambda p: p.order):
            size, level = piece.size, -1
            for at in range(len(rows) - 1, max(-1, len(rows) - 15), -1):
                main, row = rows[at]
                near = min(row, key=lambda q: abs(q.x1 - piece.x0) if q.x1 <= piece.x0 + 0.5 * size else 1e9)  # noqa: B023
                gap, big = piece.x0 - near.x1, max(size, main.size)
                off = abs(piece.y - main.y)
                if off < 0.16 * big and gap > -0.6 * big:
                    if gap >= 12 * big and off >= 0.02 * big:
                        at = level
                        break
                    if size >= 0.9 * main.size or gap < 0.5 * size:
                        break
                    # A small sign away from this line may still touch a sign of another line.
                    level = max(level, at)
                    continue
                if (-0.35 * big < gap < 0.5 * near.size and size < 0.9 * near.size
                        and min(-0.85 * near.size, near.bottom - near.y - 0.5 * size) < piece.y - near.y
                        < max(1.15 * near.size, near.top - near.y + 0.35 * size)):
                    break
                # An exponent that goes on behind its own index: x^{m_a(k)}.
                if size < 0.88 * main.size and -0.35 * size < gap < 0.5 * size and any(
                        abs(q.y - piece.y) < 0.12 * size and abs(q.size - size) < 0.15 * size  # noqa: B023
                        and 0 < piece.x0 - q.x1 < 4 * size for q in row):
                    break
                # A main sign that follows a raised one.
                if (main.size < 0.88 * size and off < 0.6 * size
                        and -0.3 * size < piece.x0 - max(q.x1 for q in row) < 0.6 * size):
                    break
            else:
                at = level
            if at < 0:
                rows.append((piece, [piece]))
                continue
            main, row = rows[at]
            row.append(piece)
            if size > main.size * 1.1 or (size >= 0.9 * main.size and piece.kind not in ("fraction", "matrix")):
                rows[at] = (piece, row)
        lines = [_flow(row) for _, row in rows]
        self.torn = _torn([row for _, row in rows], lines)
        return "\n".join(filter(None, lines))


def _torn(rows: list[list[_Piece]], lines: list[str]) -> bool:
    """Whether a part of a formula found no place.

    Then parts of two lines touch, a small part stands alone beside a large one, a large sign
    or a root has nothing behind it, or a sign carries two indices.
    """
    if any("√" in line or _broken_off(line) for line in lines):
        return True
    pieces = sorted(((piece, at) for at, row in enumerate(rows) for piece in row), key=lambda p: p[0].bottom)
    largest = [max(piece.size for piece in row) for row in rows]
    for number, (piece, at) in enumerate(pieces):
        for other, beside in pieces[number + 1:]:
            if other.bottom > piece.top + 0.5 * piece.size:
                break
            if at == beside:
                continue
            gap = max(other.x0 - piece.x1, piece.x0 - other.x1)
            shared = min(piece.top, other.top) - other.bottom
            if gap < 0.3 * min(piece.size, other.size) and shared > 0.3 * min(piece.top - piece.bottom, other.top - other.bottom):
                return True
            small, large = (piece, other) if piece.size < other.size else (other, piece)
            if (gap < 0.3 * large.size and largest[at if small is piece else beside] < 0.82 * large.size
                    and _of_formula(large) and abs(small.y - large.y) < 1.5 * large.size):
                return True
    return False


_SIGNS = re.compile(r"[^\w\s.,;:!?()„“”\"'’‘\-–—•/%&@#]")


def _of_formula(piece: _Piece) -> bool:
    return piece.kind != "text" or bool(_SIGNS.search(piece.glyphs)) or len(piece.text.strip()) < 3


def _scripts(line: str, at: int) -> tuple[int, str]:
    """Where the indices and exponents that begin here end, and their marks."""
    marks = ""
    while at < len(line) and line[at] in "^_":
        marks, at = marks + line[at], at + 1
        depth = 0
        while at < len(line):
            depth += {"{": 1, "}": -1}.get(line[at], 0)
            at += 1
            if depth <= 0:
                break
    return at, marks


def _broken_off(line: str) -> bool:
    """A large sign at the end of a line, or the same kind of index twice in a row."""
    at = 0
    while at < len(line):
        end, marks = _scripts(line, at + 1)
        if marks.count("^") > 1 or marks.count("_") > 1 or (line[at] in _BIG and not line[end:].strip()):
            return True
        at += 1
    return False


_LOOSE_ACCENT = re.compile(r"([¨´ˆ˜˚ˇ¸]) ?([A-Za-zı])")
#: Long arrows and the sign of a join are drawn from two signs.
_ARROWS = {"▷◁": "⋈", "↦→": "↦", "=⇒": "⇒", "−→": "→", "-→": "→", "⇐⇒": "⇔", "←→": "↔", "←−": "←", "⇐=": "⇐"}
_ARROW = re.compile("|".join(_ARROWS))
_BROKEN = re.compile(r"([^\W\d_]{2,})[-\u2010]\n([^\W\d_]{2,})([^\w\s]*) ?")
#: Rows of unknown signs, and the dots of a plot.
_RUN = re.compile(f"([{UNKNOWN}•○●])(?:[ \\n]?\\1)+")


def _tidy(text: str) -> str:
    """Accents beside their letter, words broken at the line end, rows of unknown signs."""
    def whole(found: re.Match[str]) -> str:
        made = unicodedata.normalize("NFC", found[2].replace("ı", "i") + _ACCENTS[found[1]])
        return made if len(made) == 1 else found[0]

    text = _ARROW.sub(lambda found: _ARROWS[found[0]], _LOOSE_ACCENT.sub(whole, text))
    written = text

    def joined(found: re.Match[str]) -> str:
        first, second, behind = found[1], found[2], found[3]
        keep = not second[0].islower() or f"{first}-{second}" in written
        return f"{first}{'-' if keep else ''}{second}{behind}\n"

    text = _BROKEN.sub(joined, text)
    text = _RUN.sub(r"\1", text)
    return text.encode("utf-8", "replace").decode("utf-8")


class PageText(NamedTuple):
    """What a page says, and why its formulas may be wrong; without doubts the text can be used as it is."""

    text: str
    doubts: tuple[str, ...] = ()


def read_page(reader: PdfReader, page: int) -> PageText:
    """The text of one page, empty for a picture without words, and whether the page itself has to be looked at."""
    texts, scan, torn = [], False, False
    for sheet in page_sheets(reader, page):
        sheet_page = _Page(sheet)
        for step in (sheet_page.hanging, sheet_page.limits, sheet_page.level_out,
                     sheet_page.integrals, sheet_page.lines, sheet_page.matrices):
            step()
        texts.append(sheet_page.text())
        scan, torn = scan or sheet.scan, torn or sheet_page.torn
    text = _tidy("\n".join(filter(None, texts)))
    unknown = text.count(UNKNOWN)
    reasons = (("the page is a scan, its words were read by a machine", scan),
               ("parts of a formula found no place in the text", torn),
               (f"signs that could not be read stand as {UNKNOWN}", unknown))
    return PageText(text, tuple(reason for reason, holds in reasons if holds))
