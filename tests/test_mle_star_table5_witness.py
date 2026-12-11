"""MLE-STAR Table 5 vs Table 6 witness (R2 spec §4, R1 completion C10).

Physical page 11 of the MLE-STAR paper holds Table 5 (spaceship-titanic,
accuracy, validation 0.8188 -> 0.8677, test 0.8033 -> 0.7343) beside Table 6
(nomad2018-predicting, RMSLE 0.0591 / 0.0559). The synthetic page built by the
R1 world carries both tables on one page, as the real one does.

Mechanical verification proves only that tokens co-occur on the page. A claim
that attributes Table 6's 0.0591 to Table 5 therefore still verifies as
``table-tokens-matched``: this witness pins that the status never claims more
(no "cell verified"), that the honest caveat travels with it, that support
stays ``unchecked`` until a person looks, and that the person's
``contradicts`` is what separates the misattribution from the true reading.
The real paper is not read here (no live material in tests); see the
completion record for the isolated real-source run.
"""

from __future__ import annotations

from test_claim_provenance import (
    NOTE_ID,
    _check,
    _claim,
    _draft_note,
    _los,
    _promote,
    _review,
)
from test_claim_provenance import world as world  # noqa: F401  (fixture)
from test_research_memory import MLE_PDF, SRC


def _table(value: str, row: str, column: str, dataset: str) -> dict:
    return {"source_id": SRC, "material_relpath": MLE_PDF,
            "evidence_type": "table-observation", "page": 11,
            "table_label": "Table 5", "row_key": row, "column_key": column,
            "value_text": value, "dataset": dataset}


def test_r2_w08_table5_reading_and_table6_misattribution_are_separated(world, tmp_path):  # noqa: F811
    _promote(world, tmp_path, [_draft_note(world, [
        {"claim_id": "claim-table5-test",
         "statement": "Without the leakage checker, spaceship-titanic test accuracy "
                      "falls from 0.8033 to 0.7343 (Table 5).",
         "evidence": [_table("0.7343", "Test", "Accuracy", "spaceship-titanic")]},
        {"claim_id": "claim-table5-misread",
         "statement": "Table 5 reports 0.0591 for spaceship-titanic.",
         "evidence": [_table("0.0591", "Test", "Accuracy", "spaceship-titanic")]},
    ], relpath=MLE_PDF, start=11, end=11)], "w08")

    rows = {row["claim_id"]: row for row in _check(world, "--note", NOTE_ID)["claims"]}
    for claim_id in ("claim-table5-test", "claim-table5-misread"):
        status = rows[claim_id]["status"]
        # Token presence is all a machine can say about either reading.
        assert status["anchor_verification"] == "table-tokens-matched"
        assert status["scientific_support"] == "unchecked"
        assert status["assessor_kind"] == "none"
        [anchor] = rows[claim_id]["anchors"]
        assert "token presence only" in anchor["detail"]
        locator = anchor["locator"]
        assert locator.get("page", locator.get("page_start")) == 11
    assert "cell-verified" not in str(rows)  # no status claims a verified table cell

    # The person who looks at page 11 separates the two readings.
    for claim_id, verdict in (("claim-table5-test", "supports"),
                              ("claim-table5-misread", "contradicts")):
        recorded = _review(world, NOTE_ID, _claim(world, claim_id), verdict, f"w08-{claim_id}")
        assert recorded.returncode == 0, recorded.stdout + recorded.stderr
    rows = {row["claim_id"]: row["status"] for row in _check(world, "--note", NOTE_ID)["claims"]}
    assert (rows["claim-table5-test"]["scientific_support"],
            rows["claim-table5-misread"]["scientific_support"]) == ("supports", "contradicts")
    assert rows["claim-table5-misread"]["anchor_verification"] == "table-tokens-matched"


def _two_table_pdf(path) -> None:
    """One page with Table 5 and Table 6 side by side, as on MLE-STAR p. 11."""
    lines = [(50, 700, "Table 5 | spaceship-titanic"), (330, 700, "Table 6 | nomad2018"),
             (50, 686, "Validation 0.8188 -> 0.8677"), (330, 686, "MLE-STAR x 0.0591"),
             (50, 672, "Test 0.8033 -> 0.7343"), (330, 672, "MLE-STAR v 0.0559")]
    stream = " ".join(f"BT /F1 9 Tf {x} {y} Td ({text}) Tj ET" for x, y, text in lines).encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream
               + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def test_r2_f03_layout_view_reads_the_pinned_page_and_only_in_the_material_form(world):  # noqa: F811
    """The passage modal's page-layout tab reads this view (R2-F03).

    It comes from the same opened, digest-pinned bytes as the excerpt, and is
    either a real ``pdftotext -layout`` rendering, in which Table 6's 0.0591
    stands in Table 6's column, or an explicit ``unavailable`` — never the
    flattened excerpt passed off as layout.
    """
    import hashlib
    import json

    relpath = "source-demo-book/two-tables.pdf"
    pdf = world.parent / "materials" / relpath
    _two_table_pdf(pdf)
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    result = _los(world, "material-span", "--material", relpath, "--pages", "pdf p. 1",
                  "--extract", "--layout", "--file-sha256", digest, "--json")
    assert result.returncode == 0, result.stdout + result.stderr
    [span] = json.loads(result.stdout)["spans"]
    assert span["pages"] == [1]
    assert span["layout_extraction"] in {"pdftotext-layout", "unavailable"}
    if span["layout_extraction"] == "pdftotext-layout":
        lines = span["layout_text"].splitlines()
        heading = next(line for line in lines if "Table 6" in line)
        row = next(line for line in lines if "0.0591" in line)
        # Same row as Table 5's validation figures, but in Table 6's column.
        assert "0.8188" in row and row.index("0.0591") > row.index("0.8677")
        assert abs(row.index("MLE-STAR") - heading.index("Table 6")) <= 2
    else:
        assert "layout_text" not in span
    # Without --layout nothing changes for existing callers.
    plain = _los(world, "material-span", "--material", relpath, "--pages", "pdf p. 1",
                 "--extract", "--json")
    assert "layout_extraction" not in json.loads(plain.stdout)["spans"][0]
    # The modal's read never follows a symlink out of the pinned file (W19).
    link = pdf.parent / "two-tables-link.pdf"
    link.symlink_to(pdf.name)
    linked = _los(world, "material-span", "--material", "source-demo-book/two-tables-link.pdf",
                  "--pages", "pdf p. 1", "--extract", "--layout", "--json")
    assert linked.returncode != 0 and "layout_text" not in linked.stdout
    # The route form has no single pinned PDF page to lay out.
    route = _los(world, "material-span", "unit-demo-l01", "route-x", "--layout", "--json")
    assert route.returncode != 0 and "--layout reads one pinned PDF" in route.stdout + route.stderr
