"""Normalized PDF region crops agree between Poppler and CoreGraphics."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from repo_builders import write_minimal_pdf

from learning_os.store.materials.evidence_verify import parse_picture_region, pdf_page_picture
from learning_os.store.materials.page_drawing import page_jpeg, region_pixels


def _jpeg_size(data: bytes) -> tuple[int, int]:
    pos = 2
    while pos + 9 < len(data):
        marker = data[pos + 1]
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return (int.from_bytes(data[pos + 7:pos + 9], "big"),
                    int.from_bytes(data[pos + 5:pos + 7], "big"))
        pos += 2 + length
    raise AssertionError("no JPEG frame header")


def test_parse_picture_region_accepts_normalized_boxes_and_refuses_others() -> None:
    assert parse_picture_region(None) is None
    assert parse_picture_region("0.0,0.5,1.0,1.0") == (0.0, 0.5, 1.0, 1.0)
    for bad in ("", "top-left", "1,2,3", "0,0,1", "0.5,0,0.5,1", "-0.1,0,1,1",
                "0,0,1.1,1", "0,0,nan,1", "0,0,1,inf"):
        with pytest.raises(ValueError):
            parse_picture_region(bad)


@pytest.mark.skipif(sys.platform != "darwin", reason="CoreGraphics is macOS-only")
@pytest.mark.skipif(subprocess.run(["which", "pdftoppm"], capture_output=True).returncode != 0,
                    reason="needs Poppler's pdftoppm")
def test_region_crop_dimensions_parity_between_poppler_and_coregraphics(tmp_path: Path) -> None:
    pdf = tmp_path / "two-pages.pdf"
    write_minimal_pdf(pdf, ["First page", "Second page"])
    content = pdf.read_bytes()
    for spec in ("0,0,0.5,0.5", "0.25,0.1,0.9,0.6", "0.0,0.5,1.0,1.0"):
        region = parse_picture_region(spec)
        drawn = pdf_page_picture(content, 2, 1000, spec)
        mac = page_jpeg(content, 2, 1000, region)
        assert drawn is not None and mac is not None
        assert drawn.startswith(b"\xff\xd8") and mac.startswith(b"\xff\xd8")
        assert _jpeg_size(drawn) == _jpeg_size(mac)
        assert max(_jpeg_size(drawn)) == 1000  # zoom the region, not the entire page
    full_poppler = pdf_page_picture(content, 1, 1000)
    full_mac = page_jpeg(content, 1, 1000)
    assert full_poppler is not None and full_mac is not None
    assert _jpeg_size(full_poppler) == _jpeg_size(full_mac) == (773, 1000)


@pytest.mark.skipif(sys.platform != "darwin", reason="CoreGraphics is macOS-only")
def test_region_poppler_failure_falls_back_to_coregraphics(tmp_path: Path, monkeypatch) -> None:
    pdf = tmp_path / "one-page.pdf"
    write_minimal_pdf(pdf, ["Page"])
    content = pdf.read_bytes()

    def no_poppler(*args, **kwargs):
        raise FileNotFoundError("pdftoppm")

    monkeypatch.setattr(subprocess, "run", no_poppler)
    mac = page_jpeg(content, 1, 1000, (0.0, 0.0, 0.5, 0.5))
    drawn = pdf_page_picture(content, 1, 1000, "0,0,0.5,0.5")
    assert mac is not None and drawn == mac


def test_zoom_bounds_and_orientation() -> None:
    assert region_pixels(600, 800, 1000, (0.25, 0.25, 0.75, 0.75)) == (2000, 375, 500, 750, 1000)
    assert region_pixels(800, 600, 1000, (0.5, 0.5, 1.0, 1.0)) == (2000, 1000, 750, 1000, 750)
    assert region_pixels(600, 800, 1000, (0, 0, 1e-8, 1e-8)) == (8000, 0, 0, 1, 1)


@pytest.mark.skipif(sys.platform != "darwin", reason="CoreGraphics is macOS-only")
def test_rotated_page_and_invalid_physical_page() -> None:
    from io import BytesIO

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800).rotate(90)
    stream = BytesIO()
    writer.write(stream)
    data = stream.getvalue()
    spec = "0,0,0.5,0.5"
    for index in (0, 2):
        assert pdf_page_picture(data, index, 1000, spec) is None
    pop = pdf_page_picture(data, 1, 1000, spec)
    mac = page_jpeg(data, 1, 1000, parse_picture_region(spec))
    assert pop and mac
    assert _jpeg_size(pop) == _jpeg_size(mac) == (1000, 750)
