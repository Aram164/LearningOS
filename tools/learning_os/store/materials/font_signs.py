"""What a code of a PDF font stands for, and how wide it is.

Three sources, in this order: the drawn shape where ``sign_shapes.json`` knows it, the
letter table of the file, the name of the sign. Shapes come first because some formula
fonts call their signs by wrong names ("D" for an equals sign). A sign none of them
explains is ``UNKNOWN``; a wrong letter is never written in its place.

Shapes need the package fontTools. Without it the names of the file are all there is.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import unicodedata
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from pypdf.generic import DictionaryObject

UNKNOWN = "⍰"
_TABLE = Path(__file__).with_name("sign_shapes.json")
#: Fonts for formulas and signs, where the name of a sign may be wrong.
_SIGN_FONT = re.compile(
    r"math|symbol|mt-?\d?(?:sy|mi|ex|extra)|rmtmi|(?:^|[+-])mt[a-z]{0,3}\d?$|pi(?:one|two|three|four|five|six|-)|"
    r"univers.*greek|mathematica|euclid|tex-|dingbats|wingdings|ms[ab]m|stmary|[tp]xex|^n\d{1,2}$", re.I)
#: Fonts whose large signs hang down from the baseline instead of standing on it.
#: Text, width, "is a blank", and for tall brackets their reach under and over the baseline.
Read = tuple[str, float, bool, tuple[float, float] | None]
#: Brackets; the empty text stands for the lower parts a tall one is put together from.
_BRACKETS = frozenset("()[]{}⟨⟩⌊⌋⌈⌉") | {""}
#: How deep the brackets of TeX's font of large signs go, by their number.
_DEPTHS = ((1.16, range(12)), (2.36, range(18, 32)), (2.96, range(32, 48)), (0.9, range(56, 60)), (1.8, (60, 61)),
           (1.76, (16, 17, *range(48, 54), 64, 65, 68, 69, *range(104, 112))), (0.6, (54, 55, 66, 67)), (0.3, (62,)))
_NO_FORMULA = re.compile("[\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u02c6-\u02dd\u00a8\u00af\u00b4\u00b8]")
_HANGING = re.compile(r"(?i:cmex|mathx|[tp]xex)|MEX|MTEX|Extension|LMMathExt|EX[A\d]")
_NAME = re.compile(r"/([A-Za-z]+(?:_[A-Za-z]+)*)(?:\.[A-Za-z0-9]+)*")
_JOINED = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "\u00a0": " ", "\u00ad": "-",
                         "\u210e": "h", "\u2206": "Δ", "\u2126": "Ω", "\u00b5": "μ", "\u2223": "|", "\u23d0": "|", "\u2225": "‖",
                         "\u22c5": "·", "\u25e6": "∘", **{chr(code): unicodedata.normalize("NFKC", chr(code))
                                           for code in range(0x1D400, 0x1D800)}, "\U0001d4c1": "ℓ"})


class _Tables(TypedDict):
    signs: dict[str, str]
    widths: dict[str, list[float]]


class _Glyph(Protocol):
    def draw(self, pen: object) -> None: ...


@cache
def _table() -> _Tables:
    table: _Tables = json.loads(_TABLE.read_text(encoding="utf-8"))
    return table


def _shapes() -> Mapping[str, str]:
    shapes: dict[str, str] = _table()["signs"]
    return shapes


def _by_order(order: str, number: int) -> str | None:
    """The sign a TeX font of this kind has at a code. Older files repeat the first codes from 161 on."""
    if order == "european" and number in (39, 96):
        return "’" if number == 39 else "‘"
    if order == "european" and number > 127:
        return chr(number) if number >= 0xC0 and number not in (0xD7, 0xDF, 0xF7, 0xFF) else {0xFF: "ß", 0xD7: "Œ", 0xF7: "œ"}.get(number)
    if order in ("roman", "european") and number in _LIGATURES and (number < 0x10) == (order == "roman"):
        return _LIGATURES[number]
    if number >= 161 and order != "european":
        number = number - 161 if number <= 170 else number - 163 if number <= 195 else 127 if number == 196 else 255
    signs = _ORDERS[order]
    if number >= len(signs):
        return chr(number) if order == "european" and 32 < number < 127 else None
    return {"\0": None, "␀": ""}.get(signs[number], signs[number])


def _order_by_widths(widths: Mapping[int, float]) -> str | None:
    """Which TeX font a nameless one is: the widths of its signs tell. None where no kind fits."""
    best, deviation = None, 0.02
    for kind, known in _table()["widths"].items():
        pairs = [(width, known[number]) for number, width in widths.items() if number < len(known) and known[number]]
        if len(pairs) < 0.9 * len(widths):
            continue
        scale = sorted(own / other for own, other in pairs)[len(pairs) // 2]
        off = sum(max(0.0, abs(own - scale * other) - 0.75) / (scale * other) for own, other in pairs) / len(pairs)
        if off < deviation - 1e-9:
            best, deviation = kind, off
    return best


def _meaningless(text: str) -> bool:
    """Control and private codes, and names like ``/H9258``, say nothing about the sign."""
    return not text or (len(text) > 1 and text[0] == "/") or any(
        ord(c) < 32 or 127 <= ord(c) < 160 or 0xE000 <= ord(c) < 0xF900 or c in "\ufffd\ufffe\uffff" for c in text)


#: ``/x65``: the name only repeats the code of a TeX text font, which is ASCII apart from the ligatures.
_CODE_NAME = re.compile(r"/x([0-9A-F]{2})")
#: The same in fonts made of drawings: ``/a101``, ``/x65``, or the letter with that code.
_NUMBER_NAME = re.compile(r"/(?:a(\d{1,3})|x([0-9A-F]{2})|.)", re.S)
#: Codes the Windows order leaves empty; a font that is not in the file shows a bullet there (ISO 32000-1, D.1).
_EMPTY_CODES = frozenset((0x7F, 0x81, 0x8D, 0x8F, 0x90, 0x9D))
_LIGATURES = {first + at: text for first in (0x0B, 0x1B) for at, text in enumerate(("ff", "fi", "fl", "ffi", "ffl"))}
#: Pieces a tall bracket is built from: its top piece reads as the bracket, the others as nothing.
#: First the old places of Adobe, then the ones of Unicode.
_TALL = {ord(piece): sign for pieces, signs in (
    ("\uf8eb\uf8ee\uf8f1\uf8f6\uf8f9\uf8fc\uf8e6", "([{)]}|"), ("\u239b\u23a1\u23a7\u239e\u23a4\u23ab\u2320\u23d0", "([{)]}∫|"))
    for piece, sign in zip(pieces, signs, strict=True)}
_TALL.update({piece: "" for piece in (*range(0xF8E5, 0xF8E8), *range(0xF8EB, 0xF8FF), *range(0x239B, 0x23AF), 0x2321)
              if piece not in _TALL})
#: Fonts that only hold strokes and arcs for drawings.
_DRAWING = re.compile(r"(?:LINEW?|LCIRCLEW?|XY(?:CIRC|DASH|[AB]TIP|BSQL|LINE|CM[AB]T)\w*?)(?:\d+|-Medium)$", re.I)

#: Large signs of the TeX formula fonts: name without its size. Parts of a tall bracket
#: read as the bracket once (its top) and as nothing below.
_TEX = {
    "parenleft": "(", "parenright": ")", "bracketleft": "[", "bracketright": "]",
    "braceleft": "{", "braceright": "}", "floorleft": "⌊", "floorright": "⌋",
    "ceilingleft": "⌈", "ceilingright": "⌉", "angbracketleft": "⟨", "angbracketright": "⟩",
    "vextendsingle": "|", "vextenddouble": "‖", "slash": "/", "backslash": "\\", "radical": "√",
    "summation": "∑", "product": "∏", "coproduct": "∐", "integral": "∫", "contintegral": "∮",
    "union": "⋃", "intersection": "⋂", "unionmulti": "⨄", "unionsq": "⨆", "logicaland": "⋀",
    "logicalor": "⋁", "circleplus": "⨁", "circlemultiply": "⨂", "circledot": "⨀",
    "hatwide": "ˆ", "hatwider": "ˆ", "hatwidest": "ˆ", "tildewide": "˜", "tildewider": "˜", "tildewidest": "˜",
    "arrowvertex": "|", "arrowdblvertex": "‖", "radicalvertex": "", "arrowhookright": "", "arrowhookleft": "",
}
#: The fixed orders of the TeX fonts, from code 0 on. ``␀`` is a piece of a larger sign: nothing to read.
_ORDERS = {
    "symbols": "−·×∗÷⋄±∓⊕⊖⊗⊘⊙◯∘•≍≡⊆⊇≤≥≼≽∼≈⊂⊃≪≫≺≻←→↑↓↔↗↘≃⇐⇒⇑⇓⇔↖↙∝′∞∈∋△▽\u0338↦∀∃¬∅ℜℑ⊤⊥ℵABCDEFGHIJKLMNOPQRSTUVWXYZ"
               "∪∩⊎∧∨⊢⊣⌊⌋⌈⌉{}⟨⟩|‖↕⇕\\≀√⨿∇∫⊔⊓⊑⊒§†‡¶♣♦♥♠",
    "italic": "ΓΔΘΛΞΠΣΥΦΨΩαβγδϵζηθικλμνξπρστυϕχψωεϑϖϱςφ↼↽⇀⇁␀␀▷◁0123456789.,</>⋆∂ABCDEFGHIJKLMNOPQRSTUVWXYZ♭♮♯⌣⌢ℓ"
              "abcdefghijklmnopqrstuvwxyzıȷ℘\u20d7⁀",
    "large": "()[]⌊⌋⌈⌉{}⟨⟩|‖/\\()()[]⌊⌋⌈⌉{}⟨⟩/\\()[]⌊⌋⌈⌉{}⟨⟩/\\/\\()[]␀␀␀␀{}␀␀␀␀␀␀␀␀␀␀⟨⟩⊔⊔∮∮⨀⨀⨁⨁⨂⨂∑∏∫⋃⋂⨄⋀⋁∑∏∫⋃⋂⨄⋀⋁∐∐ˆˆˆ˜˜˜"
             "[]⌊⌋⌈⌉{}√√√√␀␀␀␀␀␀␀␀␀␀␀␀",
    "roman": "ΓΔΘΛΞΠΣΥΦΨΩ\0\0\0\0\0ıȷ`´ˇ˘¯˚¸ßæœøÆŒØ\u0338!”#$%&’()*+,-./0123456789:;¡=¿?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[“]ˆ˙‘"
             "abcdefghijklmnopqrstuvwxyz–—˝˜¨",
    "european": "`´ˆ˜¨˝˚ˇ˘¯˙¸˛‚‹›“”„«»–—␀\0ıȷ\0\0\0\0\0",
}
_ORDER_NAMES = tuple((kind, re.compile(f"(?:{names})\\d+$", flags)) for kind, names, flags in (
    ("symbols", "cmb?sy", re.I), ("italic", "cmmib?", re.I), ("large", "cmex", re.I),
    ("roman", "cm(?:r|bx?|bxti|ti|sl|ss|ssbx|ssi|csc|dunh|u)", re.I), ("european", "(?:SF|EC)[A-SU-Z][A-Z]|dc(?:r|bx|ti|sl|ss)", 0)))
#: The double letters of MSBM, which the file calls by the plain letter.
_DOUBLE = dict(zip("CHNPQRZ", "ℂℍℕℙℚℝℤ", strict=True))
#: Fonts without any letter name their signs by one; where the sign is not known, the page says so.
_SIGNS_AS_LETTERS = {("st", "J"): "⟦", ("st", "K"): "⟧", ("te", "e"): "€", ("fe", "e"): "€"}
#: Names these fonts never have; "h" in a font of symbols is the sign at the place of "h".
_LETTERS = "abcdefghijklmnopqrstuvwxyz0123456789"
_FOREIGN = {"symbols": _LETTERS + "()!\"#$%&+,:;=?@[<>/", "italic": "=:;@[]!\"#$%&'()+",
            "large": _LETTERS + "ABCDEFGHIJKLMNOPQRSTUVWXYZ!\"#$%&'*+,-.:;<=>?@^_`"}
#: Names of TeX which the general list of names reads as another sign. The last ones only in TeX's formula fonts.
_TEX_ONLY = {"turnstileleft": "⊢", "turnstileright": "⊣", "circlecopyrt": "◯", "unionmulti": "⊎", "negationslash": "\u0338",
             "tildewide": "˜", "tildewider": "˜", "tildewidest": "˜"}
_TEX_OTHER = {**_TEX_ONLY, "phi": "ϕ", "phi1": "φ", "epsilon1": "ϵ", "theta1": "ϑ", "pi1": "ϖ", "rho1": "ϱ", "sigma1": "ς",
              "coproduct": "⨿", "triangle": "△", "triangleright": "▷", "triangleleft": "◁"}
_TEX_SIZE = re.compile(r"(?:text|display|[bB]igg?|(?P<part>tp|bt|ex|mid))(?:v\d)?$")
_TEX_EMPTY = re.compile(r"(?:bracehtip|braceleftmid|bracerightmid|brace(?:left|right)?ex|radicalbt|radicaltp|arrow(?:tp|bt|dbltp|dblbt))\w*")


def _from_name(name: str) -> str | None:
    """``/seven.lf`` is 7, ``/f_l`` is fl, ``/1`` is 1, ``/parenleftbigg`` is an opening bracket."""
    from pypdf._codecs import adobe_glyphs

    if len(name) == 2:
        return name[1]
    if code := _CODE_NAME.fullmatch(name):
        number = int(code[1], 16)
        return _LIGATURES.get(number) or (chr(number) if 32 < number < 127 else None)
    if _TEX_EMPTY.fullmatch(name[1:]):
        return ""
    if (size := _TEX_SIZE.search(name)) and (large := _TEX.get(name[1:size.start()])) is not None:
        return large if size["part"] in (None, "tp") else ""
    if (found := _NAME.fullmatch(name)) is None:
        return None
    parts = [adobe_glyphs.get("/" + part) or (part if len(part) == 1 else None)
             for part in found[1].split("_")]
    return "".join(parts) if all(parts) else None  # type: ignore[arg-type]


_WINGDINGS = {0x46: "☞", 0x4A: "☺", 0x4C: "☹", 0x6E: "■", 0x6F: "□", 0x71: "❑", 0x75: "◆", 0x76: "❖", 0xA7: "▪", 0xA8: "◻", 0xD8: "➢",
              0xDF: "←", 0xE0: "→", 0xE1: "↑", 0xE2: "↓", 0xE8: "➔", 0xF0: "⇨", 0xF3: "⇔", 0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑"}


def _symbol(text: str, font: str) -> str | None:
    """Symbol and Wingdings keep their signs in the private area, in their own fixed order."""
    from pypdf._codecs import charset_encoding

    if font.lower().startswith("wingdings") and len(text) == 1 and ord(text) in _WINGDINGS:
        return _WINGDINGS[ord(text)]
    if len(text) != 1 or not 0xF020 <= ord(text) <= 0xF0FF:
        return None
    if "symbol" in font.lower():
        found = charset_encoding["/Symbol"][ord(text) - 0xF000]
        return found if found and not _meaningless(found) else None
    return _WINGDINGS.get(ord(text) - 0xF000, "•") if "wingdings" in font.lower() else None


def _given_names(holder: DictionaryObject) -> dict[int, str]:
    """The names a file gives to the codes of a font, with their slash."""
    names: dict[int, str] = {}
    encoding = holder.get("/Encoding")
    encoding = encoding.get_object() if encoding is not None else None
    at = 0
    for item in encoding.get("/Differences", ()) if isinstance(encoding, Mapping) else ():
        item = item.get_object()
        if isinstance(item, str):
            names[at] = str(item)
            at += 1
        else:
            at = int(item)
    return names


class Face:
    """One font of a file."""

    def __init__(self, resource: DictionaryObject) -> None:
        from pypdf.generic._font import Font

        self._font = font = Font.from_font_resource(resource)
        self._resource = resource
        self._program: _Program | Literal[False] | None = None
        self._read: dict[str, Read] = {}
        self._parts: set[str] = set()       # codes for a part of a tall bracket
        self._names = _given_names(resource)
        self.name = font.name.split("+")[-1]
        self.hangs = bool(_HANGING.search(self.name))
        self._by_code = isinstance(font.encoding, str)
        self._trusted = not _SIGN_FONT.search(self.name)
        self._drawing = bool(_DRAWING.match(self.name))
        self._order = next((kind for kind, name in _ORDER_NAMES if name.search(self.name)), None)
        self._double = bool(re.match("MSBM|[TP]XSYB", self.name, re.I))
        self._no_letters = bool(re.search("stmary|MSAM|[tp]xsya|feym", self.name, re.I))
        self._numbers: dict[int, int] | None = None
        self._unit, self.em = 0.001, 1.0
        if font.sub_type == "Type3":
            # Widths of a font made of drawings count in its own unit; its letters are about half an em wide.
            # pypdf leaves the widths out where it cannot name the letters.
            matrix = [abs(float(value)) for value in resource.get("/FontMatrix", (0.001, 0, 0, 0.001, 0, 0))]
            first = int(resource.get("/FirstChar", 0))
            own = [float(width.get_object()) for width in resource.get("/Widths", ())]
            font.character_widths.update((chr(first + at), width) for at, width in enumerate(own))
            widths = [width for width in own if width > 0]
            self._unit = matrix[0] or 0.001
            self.em = 2.0 * sum(widths) / len(widths) * (matrix[3] or self._unit) if widths else 1.0
            if "/ToUnicode" not in resource:
                self._nameless(dict(enumerate(own, first)))

    def _nameless(self, widths: Mapping[int, float]) -> None:
        """A font of drawings whose names only repeat the codes of a TeX font: find out which one."""
        names = {code: _NUMBER_NAME.fullmatch(name) for code, name in self._names.items()}
        if not names or None in names.values():
            return
        self._trusted = False
        self._numbers = {code: int(name[1]) if name[1] else int(name[2], 16) if name[2] else code  # type: ignore[index]
                         for code, name in names.items()}
        own = {number: widths[code] for code, number in self._numbers.items() if widths.get(code, 0) > 0}
        if (kind := _order_by_widths(own)) and kind.startswith("text"):
            numbers = set(own)
            kind = "european" if not numbers & set(range(0x0B, 0x10)) and any(n > 127 or 15 < n < 32 for n in numbers) else (
                "roman" if kind != "text fixed" else None)
        elif kind is None and len(own) > 7 and sorted(own)[:8] == list(range(8)):
            self._numbers = {}          # numbered one after the other: the codes say nothing
        self._order = kind and kind.split()[0]
        self.hangs = self.hangs or self._order == "large"

    def read(self, raw: bytes) -> list[Read]:
        """Text, width in text units, "is a blank" and the reach of tall brackets for every code of one string."""
        if self._by_code:
            encoding = str(self._font.encoding)
            try:
                codes = raw.decode(encoding, "surrogatepass")
            except (UnicodeDecodeError, LookupError):
                codes = raw.decode("utf-16-be", "replace")
        else:
            codes = raw.decode("latin-1")
        return [self._read.get(code) or self._learn(code) for code in codes]

    def _learn(self, code: str) -> Read:
        font = self._font
        blank = code == font.space_char
        width = (font.space_width if blank else font.get_text_width(code)) * self._unit
        text = self.sign(code).translate(_JOINED)
        self._read[code] = found = (text, width, blank, self._reach(code) if text in _BRACKETS and (self.hangs or code in self._parts) else None)
        return found

    def _reach(self, code: str) -> tuple[float, float] | None:
        """How far a bracket of a formula font, or one part of it, goes under and over its baseline."""
        if outline := self.outline(code):
            assert self._program
            heights = [point[1] for _, points in outline for point in points if point]
            return min(heights) * self._program.unit, max(heights) * self._program.unit
        number = (self._numbers or {}).get(ord(code), ord(code))
        depth = next((depth for depth, numbers in _DEPTHS if number in numbers), None)
        return (-depth, 0.04) if self._order == "large" and depth else None

    def named(self, code: str) -> str | None:
        """What the tables of the file say; None where they say nothing."""
        font = self._font
        if self._by_code:
            text = font.character_map.get(code)
            if text is None and str(self._resource.get("/Encoding", "")).startswith("/Identity"):
                return None
            return code if text is None else str(text)
        if self._numbers is not None:
            number = self._numbers.get(ord(code), -1)
            if self._order and number >= 0:
                return _by_order(self._order, number)
            return _LIGATURES.get(number) or (chr(number) if 32 < number < 127 else None)
        if (known := _TEX_ONLY.get(self._names.get(ord(code), "")[1:])) is not None:
            return known
        name = font.encoding.get(ord(code), code)  # type: ignore[union-attr]
        text = str(font.character_map.get(name, name))
        if text[:1] == "/" and len(text) > 1:
            return _from_name(text)
        return text

    def sign(self, code: str) -> str:
        if self._drawing:
            return ""
        text = self.named(code)
        if text and len(text) == 2 and text[0] == text[1] and ord(text[0]) >= 0x1D400:
            text = text[0]
        if text and len(text) == 1 and (tall := _TALL.get(ord(text))) is not None:
            self._parts.add(code)
            return tall
        if self._order in _FOREIGN and not self._by_code and "TeX-" not in self.name:
            # The names inside a TeX formula font are right; its letter table may only repeat the codes.
            if (own := self._own_name(code)) is not None:
                return own
            if text and self._foreign(text, code):
                text = _by_order(str(self._order), ord(text))
        if self._double and text in _DOUBLE:
            return _DOUBLE[text]
        if self._no_letters and text and text.isascii() and text.isalnum():
            text = _SIGNS_AS_LETTERS.get((self.name[:2].lower(), text))
            if text:
                return text
        doubtful = text is None or (text != "" and _meaningless(text)) or not self._listed(code)
        if not doubtful and self._trusted:
            return str(text)
        known = _shapes().get(self.shape(code) or "")
        if known is None and self._order and "TeX-" in self.name and not self._by_code:
            known = _by_order(self._order, ord(code))       # these files name every sign after another order
        if known is not None:
            return known
        if not doubtful:
            # No formula font holds ı or ˇ: there the name of the drawing is only a number in disguise.
            return _symbol(str(text), self.name) or (UNKNOWN if _NO_FORMULA.fullmatch(str(text)) else str(text))
        return self._second_look(code, text or "")

    def _second_look(self, code: str, text: str) -> str:
        """The name inside the font program, the fixed order of Symbol, or an empty drawing."""
        if (known := _symbol(text or code, self.name)) is not None:
            return known
        if text.isspace():
            return " "
        if self._font.sub_type in ("Type1", "TrueType") and ord(code) in _EMPTY_CODES and self.glyph_name(code) is None:
            return "•"
        if self._font.sub_type == "Type3":
            return UNKNOWN
        outline = self.outline(code)
        if outline == []:
            return " "
        if self._trusted and (named := self._own_name(code)) is not None:
            return named
        placed = _by_order(self._order, ord(code)) if self._order and not self._by_code else None
        return UNKNOWN if placed is None else placed

    def _own_name(self, code: str) -> str | None:
        """What the name of the drawing says, unless it says nothing or only repeats a code."""
        special = _TEX_OTHER if self._order in _FOREIGN else _TEX_ONLY
        for name in (self._names.get(ord(code)), "/" + (self.glyph_name(code) or "")):
            sign = special.get(name[1:]) or _from_name(name) if name and len(name) > 1 else None
            if sign is not None and not (sign and (_meaningless(sign) or self._foreign(sign, code))):
                return sign
        return None

    def _foreign(self, sign: str, code: str) -> bool:
        """Whether a formula font has no such sign, so the name only repeats a code."""
        return sign in _FOREIGN.get(self._order or "", "") or (self._order == "large" and sign == code)

    def _listed(self, code: str) -> bool:
        """False for a code the font draws although its own letter table leaves it out."""
        if self._by_code or self._font.sub_type != "TrueType" or "/ToUnicode" not in self._resource:
            return True
        return code in self._font.character_map or not 32 < ord(code) < 256

    def shape(self, code: str) -> str | None:
        """A short name for the outline of one sign, the same in every file with that font."""
        if self._font.sub_type == "Type3":
            try:
                drawing = self._resource["/CharProcs"][self._names[ord(code)]].get_object().get_data()  # type: ignore[index]
            except (KeyError, AttributeError, TypeError):
                return None
            return hashlib.sha1(drawing, usedforsecurity=False).hexdigest()[:12]
        outline = self.outline(code)
        return hashlib.sha1(repr(outline).encode(), usedforsecurity=False).hexdigest()[:12] if outline else None

    def _inside(self) -> _Program | Literal[False]:
        """The font program, or False when it cannot be read (or fontTools is missing)."""
        if self._program is None:
            try:
                self._program = _Program(self._resource)
            except Exception:  # noqa: BLE001 - then only the tables of the file are left
                self._program = False
        return self._program

    def glyph_name(self, code: str) -> str | None:
        program = self._inside()
        return program.glyph(code, self._by_code) if program else None

    def outline(self, code: str) -> list[tuple[str, tuple[tuple[float, float], ...]]] | None:
        """The drawing of a sign, empty for a blank, None when it cannot be read."""
        name = self.glyph_name(code)
        if name is None or not self._program:
            return None
        try:
            from fontTools.pens.recordingPen import (  # type: ignore[import-untyped]
                DecomposingRecordingPen,
            )

            pen = DecomposingRecordingPen(self._program.glyphs)
            self._program.glyphs[name].draw(pen)
        except Exception:  # noqa: BLE001 - a broken drawing only means that the shape is unknown
            return None
        return [step for step in pen.value if step[0] not in ("closePath", "endPath")] and pen.value


class _Program:
    """The embedded font program of one font: which drawing belongs to which code."""

    def __init__(self, resource: DictionaryObject) -> None:
        holder = resource
        if "/DescendantFonts" in resource:
            holder = resource["/DescendantFonts"].get_object()[0].get_object()  # type: ignore[index]
        self._holder = holder
        from pypdf.generic import DictionaryObject as PDFDictionary
        from pypdf.generic import StreamObject

        descriptor = cast(PDFDictionary, holder["/FontDescriptor"].get_object())
        self.codes: dict[int, str] = {}
        self.unit = 0.001
        self._names = {code: name[1:] for code, name in _given_names(holder).items()}
        if "/FontFile2" in descriptor:
            self._sfnt(cast(StreamObject, descriptor["/FontFile2"].get_object()).get_data())
        elif "/FontFile3" in descriptor:
            stream = cast(StreamObject, descriptor["/FontFile3"].get_object())
            data = stream.get_data()
            if data[:4] in (b"OTTO", b"\0\1\0\0", b"true"):
                self._sfnt(data)
            else:
                self._compact(data)
        else:
            self._type1(cast(StreamObject, descriptor["/FontFile"].get_object()).get_data())

    def _sfnt(self, data: bytes) -> None:
        from fontTools.ttLib import TTFont  # type: ignore[import-untyped]

        font = TTFont(io.BytesIO(data), lazy=True)
        self.glyphs: Mapping[str, _Glyph] = font.getGlyphSet()
        self._order = font.getGlyphOrder()
        self.unit = 1.0 / font["head"].unitsPerEm
        if "cmap" in font:
            for table in font["cmap"].tables:
                self.codes.update({(code & 0xFF if code >= 0xF000 else code): name
                                   for code, name in table.cmap.items()})

    def _compact(self, data: bytes) -> None:
        from fontTools.cffLib import CFFFontSet  # type: ignore[import-untyped]

        fonts = CFFFontSet()
        fonts.decompile(io.BytesIO(data), None)
        top = fonts[fonts.fontNames[0]]
        self.glyphs = top.CharStrings
        self._order = list(top.charset)
        encoding = getattr(top, "Encoding", None)
        if isinstance(encoding, list):
            self.codes = {code: name for code, name in enumerate(encoding) if name != ".notdef"}

    def _type1(self, data: bytes) -> None:
        from fontTools.t1Lib import T1Font  # type: ignore[import-untyped]

        font = T1Font.__new__(T1Font)
        font.data, font.encoding = data, "ascii"
        self.glyphs = font.getGlyphSet()
        self._order = []
        encoding = font["Encoding"]
        if isinstance(encoding, list):
            self.codes = {code: name for code, name in enumerate(encoding) if name != ".notdef"}

    def glyph(self, code: str, by_code: bool) -> str | None:
        """The name of the drawing that belongs to a code."""
        number = ord(code)
        if by_code:
            table = self._holder.get("/CIDToGIDMap")
            table = table.get_object() if table is not None else None
            if table is not None and hasattr(table, "get_data"):
                data = table.get_data()
                number = int.from_bytes(data[2 * number:2 * number + 2], "big")
            elif self._order and str(self._order[-1]).startswith("cid"):
                cid = f"cid{number:05d}"
                return cid if cid in self.glyphs else None
            return self._order[number] if number < len(self._order) else None
        # A name given by the file wins over the order inside the font program.
        for name in (self._names.get(number), self.codes.get(number)):
            if name is not None and name in self.glyphs:
                return name
        return None
