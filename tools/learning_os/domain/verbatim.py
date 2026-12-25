"""Deterministic quotation presence, without observing files or judging support."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

Language = Literal["de", "en", "und"]
_CHARACTERS = str.maketrans({
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    "′": "'", "’": "'", "‘": "'", "\u00ad": "",
})
_LINE_HYPHEN = re.compile(r"(?<=\w)-[ \t]*\r?\n[ \t]*(?=\w)")
#: PDF extractors sometimes place a spacing diaeresis beside its vowel
#: ("f¨ur", "h¨angt", "fu¨r", "GR¨OSSE"). Rejoin it canonically instead of
#: dropping all non-alphanumeric characters (which would erase operators).
_DIAERESIS_AFTER = re.compile(r"([aeiouyAEIOUY])\u00a8")
_DIAERESIS_BEFORE = re.compile(r"\u00a8([aeiouyAEIOUY])")
_GERMAN = frozenset("der die das den dem des ein eine einer eines und oder ist sind wird werden für von mit auf im in zu zum zur dass nicht sich als auch bei aus durch eine einen einem dieser diese dieses wir man kann können sei seien gilt wenn dann".split())
_ENGLISH = frozenset("the a an and or is are was were be been being for of with on in to that not as also by from through this these those we can may let if then which it its our has have".split())

#: A boundary that existed as whitespace between two symbol-like tokens
#: (single letters, or tokens containing digits) stays significant; whitespace
#: around prose words is still ignored.  The private-use marker cannot occur in
#: extracted prose and is not a digit, so the caller's length floor is stable.
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_BOUNDARY = "\u241f"


class QuoteError(ValueError):
    """The declared excerpt or place is malformed."""


def _rejoin_diaeresis(text: str) -> str:
    def composed(match: re.Match[str]) -> str:
        return unicodedata.normalize("NFC", match.group(1) + "\u0308")

    return _DIAERESIS_BEFORE.sub(composed, _DIAERESIS_AFTER.sub(composed, text))


def _is_symbol_token(token: str) -> bool:
    """Single letters and tokens carrying digits keep case and boundaries."""
    if len(token) == 1:
        return True
    return any(ch.isdigit() for ch in token)


def _normalise_token(token: str) -> str:
    if _is_symbol_token(token):
        return unicodedata.normalize("NFC", token)
    return unicodedata.normalize("NFC", token).casefold()


def normalise(text: str) -> str:
    repaired = unicodedata.normalize(
        "NFC", _rejoin_diaeresis(text.translate(_CHARACTERS)),
    )
    out: list[str] = []
    last_token: str | None = None
    last_end: int | None = None
    for match in _TOKEN_RE.finditer(repaired):
        token = match.group(0)
        between = repaired[last_end:match.start()] if last_end is not None else ""
        if last_token is not None:
            separator = "".join(ch for ch in between if not ch.isspace())
            out.append(separator)
            if (
                not separator
                and between
                and _is_symbol_token(last_token)
                and _is_symbol_token(token)
            ):
                out.append(_BOUNDARY)
        elif between:
            out.append("".join(ch for ch in between if not ch.isspace()))
        out.append(_normalise_token(token))
        last_token = token
        last_end = match.end()
    if last_end is not None:
        tail = repaired[last_end:]
        out.append("".join(ch for ch in tail if not ch.isspace()))
    return "".join(out)


def matches(excerpt: str, observed_text: str) -> bool:
    needle = normalise(_LINE_HYPHEN.sub("", excerpt))
    if not needle:
        return False
    return any(needle in normalise(variant) for variant in (
        observed_text, _LINE_HYPHEN.sub("", observed_text)))


def excerpt_digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(normalise(text).encode("utf-8")).hexdigest()


def language(text: str) -> Language:
    words = re.findall(r"[^\W\d_]+", text.casefold())
    de = sum(word in _GERMAN for word in words)
    en = sum(word in _ENGLISH for word in words)
    if de >= 3 and de > 2 * en:
        return "de"
    if en >= 3 and en > 2 * de:
        return "en"
    return "und"


@dataclass(frozen=True)
class Quote:
    ref: str
    text: str
    page: int | None = None
    page_end: int | None = None
    window: str | None = None
    node: str = ""
    note: str = ""
    line_start: int | None = None
    line_end: int | None = None


def quote_from_mapping(item: Mapping[str, object]) -> Quote:
    ref, text = item.get("ref"), item.get("text")
    if not isinstance(ref, str) or not ref.startswith("material://"):
        raise QuoteError("quote ref must name a material:// file")
    if not isinstance(text, str) or len(text) > 300 or len(
        normalise(text).replace(_BOUNDARY, "")
    ) < 40:
        raise QuoteError("quote text needs at least 40 normalized characters and at most 300 raw characters")
    page, page_end, window = item.get("page"), item.get("page_end"), item.get("window")
    line_start, line_end = item.get("line_start"), item.get("line_end")
    if line_start is not None or line_end is not None:
        if page is not None or window is not None:
            raise QuoteError("quote line range cannot combine with a PDF page or transcript window")
        if type(line_start) is not int or type(line_end) is not int \
                or line_start < 1 or line_end < line_start:
            raise QuoteError("quote line range needs positive one-based start and end lines in order")
    elif (page is None) == (window is None):
        raise QuoteError("quote needs exactly one PDF page or transcript window")
    if page is not None and (type(page) is not int or page < 1):
        raise QuoteError("quote page must be a positive PDF page number")
    if page_end is not None and (type(page_end) is not int or page is None or page_end != page + 1):
        raise QuoteError("quote page_end may only name the next PDF page")
    if window is not None and (not isinstance(window, str) or not window.strip()):
        raise QuoteError("quote window must be a nonempty timestamp range")
    node, note = item.get("node", ""), item.get("note", "")
    if not isinstance(node, str) or not isinstance(note, str):
        raise QuoteError("quote node and note must be strings")
    return Quote(ref=ref, text=text, page=page, page_end=page_end,
                 window=window, node=node, note=note,
                 line_start=line_start, line_end=line_end)
