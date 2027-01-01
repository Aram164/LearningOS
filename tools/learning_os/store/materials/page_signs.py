"""Every sign of one PDF page with its exact place, and the thin lines drawn between them.

A PDF keeps signs and positions, not words. This follows the drawing commands of a page
(ISO 32000-1, 9.3 and 9.4) and hands over what ``page_text`` puts together. Widths and
letter tables come from pypdf's own font class. What a sign is called can be wrong in the
file itself; then its drawn shape decides, or it is unknown (``font_signs``).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, NamedTuple, cast
from weakref import WeakKeyDictionary

from learning_os.store.materials.font_signs import Face

if TYPE_CHECKING:
    from pypdf import PdfReader
    from pypdf.generic import DictionaryObject

Matrix = tuple[float, float, float, float, float, float]
_SAME: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
#: Drawings inside drawings, and commands of one page, before reading stops.
_MAX_DEPTH = 12
_PAINT = frozenset((b"f", b"F", b"f*", b"S", b"s", b"B", b"B*", b"b", b"b*"))
_FILL = _PAINT - {b"S", b"s"}
Point = tuple[float, float]
Line = tuple[float, float, float, float]
_EVERYWHERE: Line = (-math.inf, -math.inf, math.inf, math.inf)


class Sign(NamedTuple):
    """One drawn sign. ``x0`` to ``x1`` is its width on the baseline ``y``."""

    text: str
    x0: float
    x1: float
    y: float
    size: float
    hangs: bool          # a large sign of a formula font, drawn downwards from its baseline
    string: int          # signs written by one command share this number
    low: float = 0.0     # a bracket that can be tall: from where
    high: float = 0.0    # to where it goes


class Rule(NamedTuple):
    """A thin horizontal line: of a fraction, a root, a table or a frame."""

    x0: float
    x1: float
    y: float


class Sheet(NamedTuple):
    """All signs of one page that read in the same direction."""

    signs: list[Sign]
    rules: list[Rule]
    #: The page is a picture; its signs were read by a machine and lie unseen behind it.
    scan: bool = False


def _times(a: Matrix, b: Matrix) -> Matrix:
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
            a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


def _numbers(operands: Sequence[object], count: int) -> tuple[float, ...] | None:
    try:
        values = tuple(float(cast(float, value)) for value in operands[-count:])
    except (TypeError, ValueError):
        return None
    return values if len(values) == count and all(map(math.isfinite, values)) else None


#: Reading direction 0, 90, 180, 270 degrees -> how a point of the page turns upright.
_UPRIGHT: tuple[Callable[[float, float], Point], ...] = (lambda x, y: (x, y), lambda x, y: (y, -x), lambda x, y: (-x, -y), lambda x, y: (-y, x))


class _Shape(NamedTuple):
    """One filled outline, and its straight edges."""

    points: list[Point]
    edges: list[Line]


class _State:
    """What q and Q keep: where the page lies, and font, size and the distances of the text."""

    __slots__ = ("clip", "face", "leading", "letter", "mode", "place", "rise", "size", "stretch", "word")

    def __init__(self, place: Matrix) -> None:
        self.place = place
        self.clip = _EVERYWHERE             # the part of the page that is shown
        self.face: Face | None = None
        self.size = self.letter = self.word = self.leading = self.rise = self.mode = 0.0
        self.stretch = 1.0

    def copy(self) -> _State:
        other = _State(self.place)
        for name in self.__slots__:
            setattr(other, name, getattr(self, name))
        return other


#: Fonts of an open file, so a book builds each of them once.
_FACES: WeakKeyDictionary[PdfReader, dict[tuple[int, int], Face | None]] = WeakKeyDictionary()


class _Drawing:
    def __init__(self, reader: PdfReader) -> None:
        self.reader = reader
        self.faces = _FACES.setdefault(reader, {})
        self.signs: tuple[list[Sign], ...] = ([], [], [], [])
        self.lines: list[Line] = []
        self.shapes: list[_Shape] = []
        self.strings = self.written = self.unseen = 0
        #: A picture of this size hides what was written before it.
        self.large = math.inf

    def _fonts(self, resources: DictionaryObject) -> dict[str, Face | None]:
        fonts: dict[str, Face | None] = {}
        held_table = resources.get("/Font")
        if held_table is None:
            return fonts
        table = cast("DictionaryObject", held_table.get_object())
        for name in table:
            held = table.raw_get(name)
            key = (getattr(held, "idnum", 0), getattr(held, "generation", 0))
            if key[0] and key in self.faces:
                fonts[name] = self.faces[key]
                continue
            try:
                face = Face(held.get_object())
            except Exception:  # noqa: BLE001 - one broken font must not take the page away
                face = None
            fonts[name] = face
            if key[0]:
                self.faces[key] = face
        return fonts

    def _write(self, value: object, state: _State, text: Matrix) -> Matrix:
        """Place the signs of one string and return the text matrix behind it."""
        face = state.face
        raw = value if isinstance(value, bytes) else getattr(value, "original_bytes", b"")
        if face is None or not raw:
            return text
        self.strings += 1
        a, b, c, d, e, f = _times(text, state.place)
        size = state.size * face.em
        along = (a * state.stretch * state.size, b * state.stretch * state.size)
        turn = (0 if along[0] >= 0 else 2) if abs(along[0]) >= abs(along[1]) else (1 if along[1] > 0 else 3)
        upright, signs = _UPRIGHT[turn], self.signs[turn]
        height = abs(size) * math.hypot(c, d)
        e, f = e + c * state.rise, f + d * state.rise
        at = 0.0
        written = face.read(raw)
        # Some files write a word gap as letter distance behind the last letter. Inside a
        # short string a wide letter distance is a real gap too, in a long one it is style.
        apart = len(written) <= 6 and abs(state.letter) > 0.11 * abs(size)
        for number, (sign, width, blank, reach) in enumerate(written, 1):
            end = at + width * state.size * state.stretch
            step = end + (state.letter + (state.word if blank else 0.0)) * state.stretch
            shown = end if apart or number == len(written) else step
            if (sign or reach) and height > 0:
                here = (a * at + e, b * at + f)
                if not _shown(here, state.clip, height):
                    at = step
                    continue
                x0, y = upright(*here)
                x1, _ = upright(a * shown + e, b * shown + f)
                low, high = (y + height * reach[0], y + height * reach[1]) if reach else (0.0, 0.0)
                if sign:
                    self.written += 1
                    self.unseen += state.mode == _UNSEEN
                    signs.append(Sign(sign, x0, max(x0, x1), y, height, face.hangs, self.strings, low, high))
                else:
                    _lengthen(signs, x0, low, high, height)
            at = step
        return _times((1.0, 0.0, 0.0, 1.0, at, 0.0), text)

    def draw(self, content: object, resources: DictionaryObject, place: Matrix, depth: int = 0,
             clip: Line = _EVERYWHERE) -> None:
        from pypdf.generic import ContentStream

        fonts = self._fonts(resources)
        state, kept = _State(place), []
        state.clip = clip
        text = line = _SAME
        outlines: list[_Shape] = []
        here: Point | None = None
        cut = False
        for operands, command in ContentStream(content, self.reader, "bytes").operations:
            if command == b"q":
                kept.append(state.copy())
            elif command == b"Q":
                state = kept.pop() if kept else state
            elif command == b"cm":
                if values := _numbers(operands, 6):
                    state.place = _times(values, state.place)  # type: ignore[arg-type]
            elif command == b"BT":
                text = line = _SAME
            elif command == b"Tf":
                state.face = fonts.get(operands[0]) if operands else None
                if values := _numbers(operands, 1):
                    state.size = values[0]
            elif command in _NUMBER:
                if values := _numbers(operands, 1):
                    name, factor = _NUMBER[command]
                    setattr(state, name, values[0] * factor)
            elif command in (b"Td", b"TD", b"T*"):
                values = _numbers(operands, 2) if command != b"T*" else (0.0, -state.leading)
                if values:
                    if command == b"TD":
                        state.leading = -values[1]
                    text = line = _times((1.0, 0.0, 0.0, 1.0, values[0], values[1]), line)
            elif command == b"Tm":
                if values := _numbers(operands, 6):
                    text = line = values  # type: ignore[assignment]
            elif command in (b"Tj", b"'", b'"') and operands:
                if command != b"Tj":
                    text = line = _times((1.0, 0.0, 0.0, 1.0, 0.0, -state.leading), line)
                text = self._write(operands[-1], state, text)
            elif command == b"TJ" and operands and isinstance(operands[0], list):
                for item in operands[0]:
                    if isinstance(item, (bytes, str)):
                        text = self._write(item, state, text)
                    elif values := _numbers([item], 1):
                        back = -values[0] / 1000.0 * state.size * state.stretch
                        text = _times((1.0, 0.0, 0.0, 1.0, back, 0.0), text)
            elif command == b"re":
                if values := _numbers(operands, 4):
                    x, y, u, v = values[0], values[1], values[0] + values[2], values[1] + values[3]
                    outlines.append(_Shape([(x, y), (u, y), (u, v), (x, v)], [(x, y, u, v)]))
            elif command == b"m":
                here = _numbers(operands, 2)  # type: ignore[assignment]
                outlines.append(_Shape([here] if here else [], []))
            elif command == b"l":
                there = _numbers(operands, 2)
                if here and there and outlines:
                    outlines[-1].edges.append((*here, *there))  # type: ignore[arg-type]
                    outlines[-1].points.append(there)  # type: ignore[arg-type]
                here = there  # type: ignore[assignment]
            elif command in (b"c", b"v", b"y"):
                values = _numbers(operands, 6 if command == b"c" else 4)
                if here and values and outlines:
                    bend = _bend(here, values, command)
                    outlines[-1].points.extend(bend)
                    here = bend[-1]
            elif command in (b"W", b"W*"):
                cut = True
            elif command in _PAINT or command == b"n":
                if cut:
                    state.clip = _cut(state.clip, outlines, state.place)
                if command != b"n":
                    self._paint(outlines, state, command in _FILL)
                outlines, cut = [], False
            elif command == b"Do" and operands and depth < _MAX_DEPTH:
                self._inner(operands[0], resources, state, depth)

    def _paint(self, outlines: list[_Shape], state: _State, filled: bool) -> None:
        a, b, c, d, e, f = state.place
        for points, edges in outlines:
            lines = [(a * x + c * y + e, b * x + d * y + f, a * u + c * v + e, b * u + d * v + f) for x, y, u, v in edges]
            if filled and 4 <= len(points) <= 150:
                placed = [(a * x + c * y + e, b * x + d * y + f) for x, y in points]
                if _shown(placed[0], state.clip, max(x for x, _ in placed) - min(x for x, _ in placed) + 20.0):
                    self.shapes.append(_Shape(placed, lines))
            else:
                self.lines.extend(lines)

    def _inner(self, name: object, resources: DictionaryObject, state: _State, depth: int) -> None:
        held = resources.get("/XObject")
        drawing = cast("DictionaryObject", held.get_object()).get(str(name)) if held is not None else None
        drawing = cast("DictionaryObject", drawing.get_object()) if drawing is not None else None
        if drawing is None:
            return
        if drawing.get("/Subtype") != "/Form":
            a, b, c, d, _, _ = state.place
            clear = any(key in drawing for key in ("/SMask", "/Mask", "/ImageMask"))
            if not clear and abs(a * d - b * c) > self.large:
                self.unseen = self.written
            return
        matrix = _numbers(list(drawing.get("/Matrix", _SAME)), 6) or _SAME
        own = drawing.get("/Resources")
        self.draw(drawing, own.get_object() if own is not None else resources,
                  _times(matrix, state.place), depth + 1, state.clip)  # type: ignore[arg-type]


def _lengthen(signs: list[Sign], x: float, low: float, high: float, size: float) -> None:
    """A tall bracket is put together from parts: the lower ones only make the first one longer."""
    for at in range(len(signs) - 1, max(-1, len(signs) - 5), -1):
        sign = signs[at]
        if sign.high and abs(sign.x0 - x) < 0.3 * size and low < sign.high + 0.5 * size and high > sign.low - 0.5 * size:
            signs[at] = sign._replace(low=min(sign.low, low), high=max(sign.high, high))
            return


def _bend(start: Point, values: tuple[float, ...], command: bytes) -> list[Point]:
    """Points on a curve, close enough to know its form."""
    if command == b"v":
        values = (*start, *values)
    elif command == b"y":
        values = (*values, *values[2:])
    (x0, y0), (x1, y1, x2, y2, x3, y3) = start, values
    return [((1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t**3 * x3,
             (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t**3 * y3)
            for t in (0.25, 0.5, 0.75, 1.0)]


def _shown(point: Point, clip: Line, slack: float) -> bool:
    """False for what the page cuts off; what only reaches out of the shown part stays."""
    return clip[0] - slack < point[0] < clip[2] + slack and clip[1] - slack < point[1] < clip[3] + slack


def _cut(clip: Line, outlines: list[_Shape], place: Matrix) -> Line:
    """The part of the page that is still shown, never smaller than it really is."""
    a, b, c, d, e, f = place
    points = [(a * x + c * y + e, b * x + d * y + f) for shape in outlines for x, y in shape.points]
    if not points:
        return clip
    return (max(clip[0], min(x for x, _ in points)), max(clip[1], min(y for _, y in points)),
            min(clip[2], max(x for x, _ in points)), min(clip[3], max(y for _, y in points)))


_MIRROR = dict(zip("([{⟨⌊⌈|", ")]}⟩⌋⌉|", strict=True))


def _bracket(points: list[Point]) -> str | None:
    """The bracket or bar an outline shows, told by where its stroke runs at seven heights."""
    xs, ys = [x for x, _ in points], [y for _, y in points]
    left, low = min(xs), min(ys)
    wide, high = max(xs) - left, max(ys) - low
    if not (high > 5 and 0.02 * high < wide < 0.5 * high):
        return None
    strokes = []
    for share in (0.01, 0.25, 0.35, 0.5, 0.65, 0.75, 0.99):
        y = low + share * high
        cuts = [xa + (y - ya) * (xb - xa) / (yb - ya)
                for (xa, ya), (xb, yb) in zip(points, points[1:] + points[:1], strict=True) if (ya > y) != (yb > y)]
        if len(cuts) != 2:
            return None
        strokes.append(((min(cuts) - left) / wide, (max(cuts) - left) / wide))
    if all(a < 0.02 and b > 0.98 for a, b in strokes):
        return "|" if wide < 0.16 * high else None
    opens = sum(strokes[3]) < 1
    if not opens:
        strokes = [(1 - b, 1 - a) for a, b in strokes]
    sign = _form(strokes)
    return sign if opens or sign is None else _MIRROR[sign]


def _form(strokes: list[tuple[float, float]]) -> str | None:
    """Which opening bracket has its stroke here at the foot, at five heights between, and at the head."""
    foot, lower, low2, middle, high2, upper, head = ((a + b) / 2 for a, b in strokes)
    if strokes[3][0] > 0.1 or strokes[3][1] > 0.75:
        return None
    if max(abs(x - middle) for x in (lower, low2, high2, upper)) < 0.05:
        ends = tuple(a < 0.1 and b > 0.9 for a, b in (strokes[0], strokes[-1]))
        if any(ends):
            return "[" if all(ends) else "⌊" if ends[0] else "⌈"
    if max(abs(foot - head), abs(lower - upper), abs(low2 - high2)) > 0.15 or foot < 0.55 or lower < middle - 0.02:
        return None
    if lower - middle > 0.15 and low2 - middle > 0.15 and abs(lower - low2) < 0.08:
        return "{"
    if lower - middle > 0.28 and 0.1 < low2 - middle < 0.3 and foot > 0.7:
        return "⟨"
    return "(" if lower - middle < 0.3 and low2 - middle < 0.15 else None


def _root(points: list[Point]) -> float | None:
    """Where the line over the number begins when an outline is a root sign."""
    left, right = min(points), max(x for x, _ in points)
    low, top = min(y for _, y in points), max(y for _, y in points)
    high = top - low
    if not (high > 5 and 9 <= len(points) <= 40):
        return None
    start = min(x for x, y in points if y > top - 0.03 * high)
    if (right - start > 0.25 * high and start - left[0] < 1.2 * high and 0.04 < (left[1] - low) / high < 0.8
            and max(x for x, y in points if y < low + 0.05 * high) < start
            and all(y > top - 0.2 * high for x, y in points if x > start + 0.1 * high)):
        return start
    return None


#: The middle of a bracket stands this share of the letter size above the baseline.
_AXIS = 0.295


class _Found(NamedTuple):
    """A shape that is a sign: its text and its box; for a root also where its line begins."""

    text: str
    x0: float
    x1: float
    low: float
    high: float
    start: float = 0.0


def _double_bars(found: list[_Found]) -> list[_Found]:
    """Two bars close together are ``‖``."""
    out: list[_Found] = []
    for shape in sorted(found, key=lambda s: (round(s.low), s.x0)):
        last = out[-1] if out else None
        if (last and last.text == shape.text == "|" and abs(last.low - shape.low) < 0.5 and abs(last.high - shape.high) < 0.5
                and shape.x0 - last.x1 < 0.3 * (shape.high - shape.low)):
            out[-1] = last._replace(text="‖", x1=shape.x1)
        else:
            out.append(shape)
    return out


def _seat(shape: _Found, signs: list[Sign]) -> tuple[float, float, Sign] | None:
    """The place of a drawn sign among the written ones, with the size and the baseline of its line."""
    text, x0, x1, low, high, start = shape
    axis, tall = (low + high) / 2, high - low
    levels, inside = [], []
    for number, sign in enumerate(signs):
        right, left = (sign.x0 - (start if text == "√" else x1)) / sign.size, (x0 - sign.x1) / sign.size
        centre, slack = sign.y + _AXIS * sign.size, 0.1 * sign.size
        if not (-0.4 < max(right, left) < 3 and low - slack < centre < high + slack):
            continue
        beside = min(abs(right), abs(left))
        if text == "√":
            if right > -0.4:
                inside.append((right, number))
                levels.append((-sign.size, sign.size, high - 0.8 * sign.size))
            continue
        if text in "|‖":
            inside.append((beside, number))
            # The bar of a formula is always as thick as a stroke of its letters; lines of tables are thinner.
            stroke = (x1 - x0) / sign.size if text == "|" else 0.07
            if 0.8 < tall / sign.size < 4 and 0.05 < stroke < 0.11 and abs(centre - axis) < slack:
                levels.append((beside, sign.size, sign.y))
            continue
        inner = right if text in _MIRROR else left
        inside.append((inner if inner > -0.4 else 9 - inner, number))
        if sign.size * 0.7 < tall:
            off = abs(centre - axis) / sign.size
            levels.append((off + 0.1 * abs(max(right, left)), sign.size, sign.y if off < 0.3 else axis - _AXIS * sign.size))
    if not levels:
        return None
    _, size, y = min(levels)
    gap, number = min(inside)
    if text in "|‖":
        before = signs[number].x0 > x0
    else:
        before = text == "√" or (text in _MIRROR) == (gap < 9)
    reach = (0.0, 0.0) if text in "|‖" else (low, high)
    return (number - 0.5 if before else number + 0.5, x0,
            Sign(text, x0, start if text == "√" else x1, y, size, False, signs[number].string, *reach))


def _partners(placed: list[tuple[float, float, Sign]], signs: list[Sign]) -> None:
    """Two brackets of the same height that belong together share one line: the one of the signs between them."""
    waiting: list[int] = []
    for at in sorted(range(len(placed)), key=lambda k: placed[k][1]):
        sign = placed[at][2]
        if sign.text in _MIRROR:
            waiting.append(at)
        elif sign.text in _MIRROR.values():
            slack = 0.03 * (sign.high - sign.low)
            first = next((k for k in reversed(waiting) if _MIRROR[placed[k][2].text] == sign.text
                          and abs(placed[k][2].low - sign.low) < slack and abs(placed[k][2].high - sign.high) < slack), None)
            if first is not None:
                waiting.remove(first)
                other = placed[first][2]
                inner = max((one.size for one in signs if other.x1 - 1 < one.x0 and one.x1 < sign.x0 + 1
                             and sign.low < one.y + _AXIS * one.size < sign.high), default=other.size)
                fits = min(other, sign, key=lambda one: abs(one.size - inner))
                for k in (first, at):
                    placed[k] = (*placed[k][:2], placed[k][2]._replace(size=fits.size, y=fits.y))


def _drawn_signs(signs: list[Sign], shapes: list[_Shape], turn: int) -> tuple[list[Sign], list[Line]]:
    """PowerPoint draws brackets, bars and roots of a formula as shapes. Each becomes a sign of its line.

    The second result are the straight edges of all other shapes, and the lines over the numbers under a root.
    """
    found, lines = [], []
    back = {0: 0, 1: 3, 2: 2, 3: 1}[turn]
    for points, edges in shapes:
        upright = [_UPRIGHT[turn](x, y) for x, y in points]
        text, start = _bracket(upright), None
        if text is None:
            start = _root(upright)
        x0, x1 = min(x for x, _ in upright), max(x for x, _ in upright)
        low, high = min(y for _, y in upright), max(y for _, y in upright)
        if text or start is not None:
            found.append(_Found(text or "√", x0, x1, low, high, start or 0.0))
        elif high - low < 4 and x1 - x0 > 3 * (high - low):
            # A thick line is a thin filled box: one line through its middle.
            middle = (low + high) / 2
            lines.append((*_UPRIGHT[back](x0, middle), *_UPRIGHT[back](x1, middle)))
        else:
            lines += edges
    placed = []
    for shape in _double_bars(found):
        if seat := _seat(shape, signs):
            placed.append(seat)
            if shape.text == "√":
                lines.append((*_UPRIGHT[back](shape.start, shape.high), *_UPRIGHT[back](shape.x1, shape.high)))
    _partners(placed, signs)
    if placed:
        keyed = [*((float(k), 0.0, sign) for k, sign in enumerate(signs)), *placed]
        signs = [sign for _, _, sign in sorted(keyed, key=lambda p: p[:2])]
    return signs, lines


#: The writing mode of text that a scanner puts behind its picture.
_UNSEEN = 3
_NUMBER = {b"Tc": ("letter", 1.0), b"Tw": ("word", 1.0), b"Tz": ("stretch", 0.01),
           b"TL": ("leading", 1.0), b"Ts": ("rise", 1.0), b"Tr": ("mode", 1.0)}


def page_sheets(reader: PdfReader, page: int) -> Iterator[Sheet]:
    """The signs of a page, one sheet per reading direction, the fullest first."""
    leaf = reader.pages[page - 1]
    content = leaf.get("/Contents")
    if content is None:
        return
    drawing = _Drawing(reader)
    left, low, right, top = (float(x) for x in leaf.mediabox)
    drawing.large = 0.5 * abs((right - left) * (top - low))
    # What lies beside the page is never seen.
    left, low, right, top = (float(x) for x in leaf.cropbox)
    seen = (min(left, right), min(low, top), max(left, right), max(low, top)) if drawing.large else _EVERYWHERE
    drawing.draw(content.get_object(), cast("DictionaryObject", leaf["/Resources"].get_object()), _SAME, clip=seen)
    fullest = max(range(4), key=lambda k: len(drawing.signs[k]))
    signs, lines = _drawn_signs(drawing.signs[fullest], drawing.shapes, fullest)
    for turn in sorted(range(4), key=lambda k: -len(drawing.signs[k])):
        if not drawing.signs[turn]:
            continue
        rules = set()
        for x0, y0, x1, y1 in (*drawing.lines, *lines):
            (xa, ya), (xb, yb) = _UPRIGHT[turn](x0, y0), _UPRIGHT[turn](x1, y1)
            if abs(ya - yb) < 1.6 and abs(xa - xb) > 1.5:
                rules.add(Rule(round(min(xa, xb), 1), round(max(xa, xb), 1), round((ya + yb) / 2, 1)))
        yield Sheet(signs if turn == fullest else drawing.signs[turn], sorted(rules, key=lambda r: (r.x1 - r.x0, r)),
                    scan=2 * drawing.unseen > drawing.written)
