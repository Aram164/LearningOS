"""The fixed quotation comparison preserves mathematical distinctions."""

from __future__ import annotations

import unicodedata

import pytest

from learning_os.domain.verbatim import (
    QuoteError,
    excerpt_digest,
    language,
    matches,
    normalise,
    quote_from_mapping,
)


@pytest.mark.parametrize(("excerpt", "page"), [
    ("ff fi fl ffi ffl", "ﬀ ﬁ ﬂ ﬃ ﬄ"),
    ("a'b'c'", "a′b’c‘"),
    ("Vollständigkeit", "Vollständig-\nkeit"),
    ("Bolzano-Weierstraß", "Bolzano-\nWeierstraß"),
    ("Wahrscheinlichkeit", "Wahr\u00adscheinlichkeit"),
    ("then ∃M", "then∃M"),
    ("GRÖSSE", unicodedata.normalize("NFD", "Größe")),
])
def test_fixed_variants_match(excerpt, page):
    assert matches(excerpt, page)


def test_matching_does_not_compatibility_fold_math_or_punctuation():
    assert not matches("x2", "x²")
    assert not matches("R", "ℝ")
    assert not matches("x-y", "x+y")
    assert not matches("", "any material")
    assert normalise("Vollständig-keit") != normalise("Vollständigkeit")


def test_digest_is_of_the_same_normalized_excerpt():
    assert excerpt_digest(" Die   Größe ") == excerpt_digest("DIEGRÖSSE")


@pytest.mark.parametrize(("text", "expected"), [
    ("Wenn die Folge einen Grenzwert hat, dann ist dieser für die Folge eindeutig.", "de"),
    ("If the sequence has a limit then this limit is unique for the sequence.", "en"),
    ("The Folge ist schön.", "und"),
])
def test_language_is_a_reported_observation(text, expected):
    assert language(text) == expected


@pytest.mark.parametrize(("text", "accepted"), [
    ("a" * 39, False), ("a" * 40, True),
    ("a" * 300, True), ("a" * 301, False),
    ("a " * 39, False),
])
def test_quote_bounds(text, accepted):
    item = {"ref": "material://source-book/book.pdf", "text": text, "page": 1}
    if accepted:
        assert quote_from_mapping(item).text == text
    else:
        with pytest.raises(QuoteError):
            quote_from_mapping(item)


@pytest.mark.parametrize("place", [
    {}, {"page": True}, {"page": 0}, {"page": 1, "window": "00:00-00:30"},
    {"page": 1, "page_end": 3}, {"window": "00:00-00:30", "page_end": 2},
])
def test_quote_requires_one_explicit_valid_place(place):
    with pytest.raises(QuoteError):
        quote_from_mapping({"ref": "material://source-book/book.pdf", "text": "a" * 40, **place})


@pytest.mark.parametrize("place", [
    {"line_start": 1}, {"line_end": 1}, {"line_start": True, "line_end": 2},
    {"line_start": 0, "line_end": 2}, {"line_start": 3, "line_end": 2},
    {"line_start": 1, "line_end": 2, "page": 1},
    {"line_start": 1, "line_end": 2, "window": "00:00-00:30"},
    {"line_start": 1, "line_end": 2, "page_end": 2},
])
def test_text_quote_requires_one_complete_valid_line_range(place):
    with pytest.raises(QuoteError):
        quote_from_mapping({"ref": "material://source-book/guide.md", "text": "a" * 40, **place})


def test_text_quote_preserves_one_based_inclusive_lines():
    quote = quote_from_mapping({"ref": "material://source-book/guide.md", "text": "a" * 40,
                                "line_start": 2, "line_end": 4})
    assert (quote.line_start, quote.line_end) == (2, 4)
    assert quote.page is None and quote.window is None


def test_a_quote_is_found_with_pdf_tolerance_but_operators_stay_significant():
    from learning_os.domain.relations import quote_on_page

    page = "Der Beweis h\u00a8angt daran, daß die Funktion diffe-\nrenzierbar ist: \ufb01nite Summe, f(x) = 2x + 1."
    for quote in ("Beweis hängt daran", "Funktion differenzierbar ist", "finite Summe", "f(x)  =  2x + 1"):
        assert quote_on_page(quote, page), quote
    for quote in ("Beweis hinkt daran", "", " … ", "2x + 2"):
        assert not quote_on_page(quote, page), quote

    # German extraction artifacts: loose diaeresis, ligatures, soft and line-end hyphens, NFD.
    page_more = (
        "f\u00a8ur jedes x ist die Folge vollst\u00e4ndig; Wahr\u00adscheinlichkeit, "
        "Vollst\u00e4ndig-\nkeit, Bolzano-\nWeierstra\u00df, Gr\u00f6\u00dfe, \ufb01nite."
    )
    for quote in (
        "für jedes x", "Wahrscheinlichkeit", "Vollständigkeit", "Bolzano-Weierstraß",
        "GRÖSSE", "finite", "Vollständig-keit",
    ):
        if quote == "Vollständig-keit":
            assert not quote_on_page(quote, "Vollständigkeit")
        else:
            assert quote_on_page(quote, page_more), quote
    assert quote_on_page("GRÖSSE", unicodedata.normalize("NFD", "Größe"))

    # A changed operator or removed separator must never match.
    for quote, observed in (
        ("x + y", "x − y"),
        ("F(X) = 2x + 1", "f(x) = 2x + 1"),
        ("x = 0", "x ≠ 0"),
        ("x < y", "x > y"),
        ("a / b", "ab"),
        ("x2", "x²"),
        ("R", "ℝ"),
        ("x-y", "x+y"),
        ("Vollständig-keit", "Vollständigkeit"),
        ("A", "a"),
        ("x y", "xy"),
        ("a b", "ab"),
    ):
        assert not quote_on_page(quote, observed), (quote, observed)
    assert quote_on_page("x y", "x y")
    assert quote_on_page("A and B", "A and B")
    assert not quote_on_page("A and B", "a and b")
