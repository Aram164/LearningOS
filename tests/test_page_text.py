"""The page text with formulas, and the reasons to look at a page itself (ADR-035)."""

from __future__ import annotations

from pathlib import Path

import pytest

from learning_os.store.materials.pdf_text import pdf_page, pdf_reader

FONTS = b"<< /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> /F2 << /Type /Font /Subtype /Type1 /BaseFont /Symbol >> >>"


def page(drawing: str):
    """Read one page drawn by these PDF commands."""
    body = drawing.encode("latin-1")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] /Contents 4 0 R /Resources << /Font " + FONTS + b" >> >>",
               b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream"]
    out, places = b"%PDF-1.4\n", []
    for number, held in enumerate(objects, 1):
        places.append(len(out))
        out += str(number).encode() + b" 0 obj\n" + held + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 5\n0000000000 65535 f \n" + b"".join(f"{place:010d} 00000 n \n".encode() for place in places)
    out += b"trailer << /Size 5 /Root 1 0 R >>\nstartxref\n" + str(start).encode() + b"\n%%EOF"
    return pdf_page(pdf_reader(out), 1)


def put(text: str, x: float, y: float, size: float = 10, font: str = "F1") -> str:
    return f"BT /{font} {size} Tf {x} {y} Td ({text}) Tj ET\n"


BRACKET = "{0} {1} m {2} {1} l {2} {3} l {4} {3} l {4} {5} l {2} {5} l {2} {6} l {0} {6} l h f\n"


def bracket(x: float, low: float, high: float, *, opens: bool) -> str:
    stroke, end = (x + 1, x + 4) if opens else (x + 3, x)
    return BRACKET.format(x if opens else x + 4, low, end, low + 1, stroke, high - 1, high)


@pytest.mark.parametrize(("drawing", "text"), [
    (put("The plain words of a page.", 50, 200), "The plain words of a page."),
    (put("x", 50, 200) + put("2", 55.2, 204, 7), "x^2"),
    (put("x", 50, 200) + put("i", 55.2, 198, 7), "x_i"),
    (put("x", 50, 200) + put("i", 55.2, 198, 7) + put("2", 55.2, 204, 7), "x_i^2"),
    (put("x =", 20, 200) + put("a+b", 50, 207) + "50 202.5 m 67 202.5 l S\n" + put("c", 56, 193),
     "x = \\frac{a+b}{c}"),
    (put("seen", 50, 200) + put("beside the page", 500, 200), "seen"),
    (put("seen", 50, 200) + "q 0 0 100 100 re W n\n" + put("cut off", 50, 250) + "Q\n", "seen"),
], ids=["prose", "exponent", "index", "both", "fraction", "beside-the-page", "cut-off"])
def test_a_page_is_written_as_it_stands(drawing, text):
    read = page(drawing)
    assert (read.text, read.doubts) == (text, ())


def test_rows_between_drawn_brackets_are_a_matrix():
    drawing = (put("A =", 20, 200) + bracket(42, 184, 220, opens=True) + put("1", 50, 208) + put("2", 70, 208)
               + put("3", 50, 191) + put("4", 70, 191) + bracket(79, 184, 220, opens=False))
    assert page(drawing).text == "A = [1 & 2 \\\\ 3 & 4]"


def test_a_root_without_its_line_sends_the_reader_to_the_page():
    read = page(put("\\326", 50, 200, font="F2") + put("x + 1", 56, 200))
    assert "√" in read.text
    assert read.doubts == ("parts of a formula found no place in the text",)


def test_a_loose_limit_sends_the_reader_to_the_page():
    read = page(put("\\345", 50, 200, 14, font="F2"))
    assert read.doubts


def test_the_unseen_words_of_a_scan_are_no_proof_of_a_formula():
    read = page("3 Tr\n" + put("Der Satz gilt", 50, 200))
    assert read.text == "Der Satz gilt"
    assert read.doubts == ("the page is a scan, its words were read by a machine",)


def test_an_empty_page_has_neither_text_nor_doubt():
    assert page("") == ("", ())


def test_the_note_on_a_page_names_the_picture(tmp_path: Path):
    from learning_os.store.materials.pdf_text import glyph_advisory

    assert glyph_advisory("fine", page_handle="0123456789ab:3") is None
    note = glyph_advisory("x", page_handle="0123456789ab:3", doubts=("the page is a scan",))
    assert note is not None
    assert str(note["reason"]).startswith("The page is a scan. Look at the page picture")
    assert note["recommended_command"] == "material-span 0123456789ab:3 --picture"
