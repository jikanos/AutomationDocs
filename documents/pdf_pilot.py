"""Offline pilot for a checked, single-image-per-page scan. No storage or OCR calls."""

import re
from hashlib import sha256
from io import BytesIO
from math import isclose, isfinite
from pathlib import Path
from threading import Lock

from PIL import Image
from pypdf import PdfReader
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from analyzer.analyzer_core.contract import extract_pages

_FONT_LOCK = Lock()  # Registered fonts and subset state are process-wide.


def _require(test, reason):
    if not test:
        raise ValueError(reason)


def _number(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    _require(type(value) in (float, int) and 0 <= value <= 2**31 - 1 and isfinite(value),
             "invalid_coordinate")
    return value


def _plain_jpeg(obj):
    """Reuse a simple JPEG scan, without copying PDF resources or embedded metadata."""
    if obj.get("/Filter") != "/DCTDecode" or obj.get("/DecodeParms"):
        return None
    data = obj.get_data()
    # Restrict passthrough to one complete scan, without extra payloads or thumbnails.
    if (not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9")
            or data.count(b"\xff\xd9") != 1 or data.count(b"\xff\xda") != 1):
        return None
    # Pillow reads the header only. Also reject comments and application data
    # after the scan, allowing just an optional leading JFIF header.
    start = 20 if data.startswith(b"\xff\xd8\xff\xe0\x00\x10JFIF\0") else 2
    if re.compile(rb"\xff[\xe0-\xef\xfe]").search(data, start):
        return None
    with Image.open(BytesIO(data)) as jpeg:
        expected = "L" if obj["/ColorSpace"] == "/DeviceGray" else "RGB"
        _require(jpeg.format == "JPEG" and jpeg.mode == expected
                 and jpeg.size == (obj["/Width"], obj["/Height"]), "invalid_jpeg")
        for marker, payload in jpeg.applist:
            if not (marker == "APP0" and len(payload) == 14 and payload.startswith(b"JFIF\0")
                    and payload.endswith(b"\0\0")):
                return None
    return ImageReader(BytesIO(data))


def _scan(page):
    """Keep the original image axes. /Rotate is a separate display transform."""
    box = page.mediabox
    w, h = float(box.width), float(box.height)
    rotation = page.rotation
    _require(isinstance(rotation, int) and not isinstance(rotation, bool) and rotation % 90 == 0
             and page.user_unit == 1 and not page.get("/Annots")
             and list(page.cropbox) == list(box) and box.left == box.bottom == 0
             and 0 < w <= 14400 and 0 < h <= 14400, "unsupported_page")
    # Never clone the PDF object tree or copy unrelated page resources.
    extent, stack, tag = (1, 1), [], None
    content = page.get_contents()
    _require(content is not None, "missing_scan")
    for args, op in content.operations:
        if op == b"q":
            stack.append(extent)
        elif op == b"Q":
            _require(stack, "invalid_graphics_state")
            extent = stack.pop()
        elif op == b"cm":
            a, b, c, d, x, y = map(float, args)
            _require(a > 0 and d > 0 and b == c == x == y == 0, "unsupported_transform")
            extent = (extent[0] * a, extent[1] * d)
        elif op == b"Do":
            _require(tag is None and isclose(extent[0], w, abs_tol=.001)
                     and isclose(extent[1], h, abs_tol=.001), "unsupported_image_layout")
            tag = args[0]
        elif op not in (b"BT", b"ET", b"Tf", b"TL"):
            raise ValueError("unsupported_page_content")
    _require(tag and not stack, "missing_scan")
    obj = page["/Resources"]["/XObject"][tag]
    _require(obj.get("/Subtype") == "/Image" and obj.get("/BitsPerComponent") == 8
             and obj.get("/ColorSpace") in ("/DeviceRGB", "/DeviceGray")
             and not any(k in obj for k in ("/SMask", "/Mask", "/Decode", "/OC", "/ImageMask"))
             and obj["/Width"] > 0 and obj["/Height"] > 0
             and obj["/Width"] * obj["/Height"] <= 20_000_000, "unsupported_image")
    scan = _plain_jpeg(obj)
    if scan is None:
        image = page.images[tag].image
        _require(image and image.size == (obj["/Width"], obj["/Height"]), "invalid_image_size")
        scan = ImageReader(image.convert("RGB"))
    return scan, w, h, rotation % 360


def _items(item, key):
    children = item.get(key)
    _require(isinstance(children, list) and children and all(isinstance(v, dict) for v in children),
             "incomplete_ocr")
    return children


def _words(annotation, w, h):
    _require(isinstance(annotation, dict), "unsupported_ocr")
    for field in ("angle", "rotate"):
        angle = annotation.get(field, 0)
        _require(not isinstance(angle, bool) and angle in (0, "0", "ANGLE_0"), "unsupported_ocr")
    width, height = (_number(annotation.get(k)) for k in ("width", "height"))
    _require(width > 0 and height > 0 and isclose(width / height, w / h, rel_tol=.005),
             "ocr_geometry_mismatch")
    words = []
    for block in _items(annotation, "blocks"):
        for line in _items(block, "lines"):
            for word in _items(line, "words"):
                value = word.get("text")
                _require(isinstance(value, str) and value.strip() and value.isprintable(), "invalid_word")
                box = word.get("boundingBox")
                _require(isinstance(box, dict), "missing_box")
                pts = [(_number(p.get("x", 0)), _number(p.get("y", 0)))
                       for p in _items(box, "vertices")]
                _require(len(pts) == 4, "invalid_box")
                (x, y), (right, bottom) = pts[0], pts[2]
                # Accept either winding from top left, but reject slanted or crossed boxes.
                _require(0 <= x < right <= width and 0 <= y < bottom <= height
                         and {pts[1], pts[3]} == {(right, y), (x, bottom)}, "invalid_box")
                words.append((value, w*x/width, h*(1-bottom/height),
                              w*(right-x)/width, h*(bottom-y)/height))
    full = extract_pages([annotation])[0]["text"]
    _require("".join(full.split()) == "".join("".join(w[0].split()) for w in words),
             "incomplete_ocr")
    # On rotated sheets readers may not infer spaces from the word positions.
    # Preserve separators from the OCR text without inventing spaces at punctuation.
    boundaries = set()
    offset = 0
    for token in full.split():
        offset += len(token)
        boundaries.add(offset)
    boundaries.discard(offset)
    return words, boundaries


def _layer(canvas, words, boundaries, font):
    face = pdfmetrics.getFont(font).face
    offset = 0
    for value, x, y, width, height in words:
        _require(all(face.charToGlyph.get(ord(c)) for c in value), "missing_glyph")
        size = height * 1000 / (face.ascent - face.descent)
        advance = pdfmetrics.stringWidth(value, font, size)
        _require(advance > 0, "invalid_word_width")
        run = canvas.beginText(x, y - size * face.descent / 1000)
        run.setFont(font, size)
        run.setTextRenderMode(3)
        run.setHorizScale(100 * width / advance)
        offset += len("".join(value.split()))
        # Fit the word itself inside its box, then emit the separator.
        run.textOut(value + (" " if offset in boundaries else ""))
        canvas.drawText(run)


def build_pdf(source_bytes, pages, first, last, font_path):
    """Return a derivative for inclusive 1-based pages. Caller checks identity and SHA-256."""
    _require(isinstance(source_bytes, bytes) and 0 < len(source_bytes) <= 10_000_000, "invalid_source")
    source = PdfReader(BytesIO(source_bytes), strict=True)
    _require(not source.is_encrypted and "/AcroForm" not in source.root_object
             and "/Perms" not in source.root_object and "/OCProperties" not in source.root_object,
             "unsupported_pdf")
    _require(isinstance(pages, list) and len(source.pages) == len(pages) <= 200, "page_count_mismatch")
    _require(type(first) is int and type(last) is int and 1 <= first <= last <= len(pages),
             "invalid_range")
    ttf = Path(font_path).read_bytes()
    font = "OCR-" + sha256(ttf).hexdigest()
    output = BytesIO()
    with _FONT_LOCK:
        if font not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(font, BytesIO(ttf)))
        canvas = Canvas(output, pageCompression=1, invariant=True)
        for index in range(first - 1, last):
            scan, w, h, rotation = _scan(source.pages[index])
            # OCR coordinates refer to the displayed sheet. Canvas uses its visible
            # size to set MediaBox, but draws in the unrotated PDF coordinate system.
            visible = (h, w) if rotation in (90, 270) else (w, h)
            words, boundaries = _words(pages[index], *visible)
            canvas.setPageSize(visible)
            canvas.setPageRotation(rotation)
            canvas.drawImage(scan, 0, 0, w, h)
            # Map only the invisible text back to native user space. showPage
            # resets the transform, so consecutive sheets may differ in rotation.
            if rotation == 90:
                canvas.transform(0, 1, -1, 0, w, 0)
            elif rotation == 180:
                canvas.transform(-1, 0, 0, -1, w, h)
            elif rotation == 270:
                canvas.transform(0, -1, 1, 0, 0, h)
            _layer(canvas, words, boundaries, font)
            canvas.showPage()
        canvas.save()
    return output.getvalue()
