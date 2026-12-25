"""One PDF page drawn inside Python by the library that ships with macOS.

The page tool of the Codex chat may start no program (ADR-026), so Poppler cannot draw
there. CoreGraphics draws the same page from the same bytes. Elsewhere there is no such
library and no picture.
"""

from __future__ import annotations

import ctypes
from typing import cast

_REF, _SIZE, _NUMBER, _WHOLE = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_double, ctypes.c_int32
_LONG, _BYTES, _NONE = ctypes.c_long, ctypes.c_char_p, (ctypes.c_void_p, None)
_MEDIA_BOX, _RGB_NO_ALPHA, _UTF8 = 0, 5, 0x08000100


class _Rect(ctypes.Structure):
    _fields_ = [(name, _NUMBER) for name in ("x", "y", "width", "height")]


class _Transform(ctypes.Structure):
    _fields_ = [(name, _NUMBER) for name in ("a", "b", "c", "d", "x", "y")]


def _call(library: ctypes.CDLL, name: str, result: type | None, *typed: tuple[type, object]) -> object:
    function = getattr(library, name)
    function.restype, function.argtypes = result, [kind for kind, _ in typed]
    answer: object = function(*(value for _, value in typed))
    return answer


def region_pixels(wide: float, high: float, side: int,
                  region: tuple[float, float, float, float]) -> tuple[int, int, int, int, int]:
    """Scale the selected area to fit, capping magnification at 8x for tiny boxes."""
    x0, y0, x1, y1 = region
    span = max(wide * (x1 - x0), high * (y1 - y0), max(wide, high) / 8)
    target = round(side * max(wide, high) / span)
    scale = target / max(wide, high)
    left, top = int(wide * scale * x0), int(high * scale * y0)
    width = max(1, min(side, round(wide * scale * (x1 - x0))))
    height = max(1, min(side, round(high * scale * (y1 - y0))))
    return target, left, top, width, height


def page_jpeg(content: bytes, page: int, side: int,
              region: tuple[float, float, float, float] | None = None) -> bytes | None:
    """``page`` with ``side`` pixels on its longer side; None when it cannot be drawn.

    With ``region`` (normalized x0, y0, x1, y1 in display orientation) only that
    crop is drawn, fitting the longer side with a maximum 8x zoom.
    """
    try:
        cf, cg, io = (ctypes.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")
                      for name in ("CoreFoundation", "CoreGraphics", "ImageIO"))
    except OSError:
        return None
    data = _call(cf, "CFDataCreate", _REF, _NONE, (_BYTES, content), (_LONG, len(content)))
    source = _call(cg, "CGDataProviderCreateWithCFData", _REF, (_REF, data))
    document = _call(cg, "CGPDFDocumentCreateWithProvider", _REF, (_REF, source))
    sheet = _call(cg, "CGPDFDocumentGetPage", _REF, (_REF, document), (_SIZE, page))
    if not sheet:
        return None
    box = cast(_Rect, _call(cg, "CGPDFPageGetBoxRect", _Rect, (_REF, sheet), (_WHOLE, _MEDIA_BOX)))
    turned = cast(int, _call(cg, "CGPDFPageGetRotationAngle", _WHOLE, (_REF, sheet))) % 180
    wide, high = (box.height, box.width) if turned else (box.width, box.height)
    scale = side / max(wide, high, 1)
    left = top = 0
    width, height = max(1, round(wide * scale)), max(1, round(high * scale))
    if region is not None:
        target, left, y, width, height = region_pixels(wide, high, side, region)
        scale = target / max(wide, high)
        top = round(high * scale) - y - height
    pixels = ((_SIZE, width), (_SIZE, height))
    colours = _call(cg, "CGColorSpaceCreateDeviceRGB", _REF)
    canvas = _call(cg, "CGBitmapContextCreate", _REF, _NONE, *pixels, (_SIZE, 8), (_SIZE, 0),
                   (_REF, colours), (ctypes.c_uint32, _RGB_NO_ALPHA))
    _call(cg, "CGContextSetRGBFillColor", None, (_REF, canvas), *[(_NUMBER, 1)] * 4)
    if left or top:
        _call(cg, "CGContextTranslateCTM", None, (_REF, canvas), (_NUMBER, -left), (_NUMBER, -top))
    _call(cg, "CGContextScaleCTM", None, (_REF, canvas), (_NUMBER, scale), (_NUMBER, scale))
    whole_page = (_Rect, _Rect(0, 0, wide, high))
    _call(cg, "CGContextFillRect", None, (_REF, canvas), whole_page)
    upright = _call(cg, "CGPDFPageGetDrawingTransform", _Transform, (_REF, sheet), (_WHOLE, _MEDIA_BOX),
                    whole_page, (_WHOLE, 0), (ctypes.c_bool, True))
    _call(cg, "CGContextConcatCTM", None, (_REF, canvas), (_Transform, upright))
    _call(cg, "CGContextDrawPDFPage", None, (_REF, canvas), (_REF, sheet))
    picture = _call(cg, "CGBitmapContextCreateImage", _REF, (_REF, canvas))
    jpeg = _call(cf, "CFDataCreateMutable", _REF, _NONE, (_LONG, 0))
    kind = _call(cf, "CFStringCreateWithCString", _REF, _NONE, (_BYTES, b"public.jpeg"),
                 (ctypes.c_uint32, _UTF8))
    file = _call(io, "CGImageDestinationCreateWithData", _REF, (_REF, jpeg), (_REF, kind), (_SIZE, 1), _NONE)
    _call(io, "CGImageDestinationAddImage", None, (_REF, file), (_REF, picture), _NONE)
    if not _call(io, "CGImageDestinationFinalize", ctypes.c_bool, (_REF, file)):
        return None
    return ctypes.string_at(cast(int, _call(cf, "CFDataGetBytePtr", _REF, (_REF, jpeg))),
                            cast(int, _call(cf, "CFDataGetLength", _LONG, (_REF, jpeg))))
