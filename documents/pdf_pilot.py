"""Offline pilot for a checked, single-image-per-page scan. No storage or OCR calls."""

from hashlib import sha256
from io import BytesIO
from math import isclose, isfinite
from pathlib import Path
from threading import Lock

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


def _scan(page):
    """Accept only a single upright image covering the complete page."""
    box = page.mediabox
    w, h = float(box.width), float(box.height)
    _require(not page.rotation and page.user_unit == 1 and not page.get("/Annots")
             and list(page.cropbox) == list(box) and box.left == box.bottom == 0
             and 0 < w <= 14400 and 0 < h <= 14400, "unsupported_page")
    # Keep only decoded pixels. Never clone the PDF object tree or metadata.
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
             and 0 < obj["/Width"] * obj["/Height"] <= 20_000_000, "unsupported_image")
    image = page.images[tag].image
    _require(image and image.size == (obj["/Width"], obj["/Height"]), "invalid_image_size")
    return image.convert("RGB"), w, h


def _items(item, key):
    children = item.get(key)
    _require(isinstance(children, list) and children and all(isinstance(v, dict) for v in children),
             "incomplete_ocr")
    return children


def _words(annotation, w, h):
    _require(isinstance(annotation, dict) and not isinstance(annotation.get("angle"), bool)
             and annotation.get("angle", 0) in (0, "0", "ANGLE_0"),
             "unsupported_ocr")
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
                _require(0 <= x < right <= width and 0 <= y < bottom <= height
                         and pts[1] == (right, y) and pts[3] == (x, bottom), "invalid_box")
                words.append((value, w*x/width, h*(1-bottom/height),
                              w*(right-x)/width, h*(bottom-y)/height))
    full = extract_pages([annotation])[0]["text"]
    _require("".join(full.split()) == "".join("".join(w[0].split()) for w in words),
             "incomplete_ocr")
    return words


def _layer(canvas, words, font):
    face = pdfmetrics.getFont(font).face
    for value, x, y, width, height in words:
        _require(all(face.charToGlyph.get(ord(c)) for c in value), "missing_glyph")
        size = height * 1000 / (face.ascent - face.descent)
        advance = pdfmetrics.stringWidth(value, font, size)
        _require(advance > 0, "invalid_word_width")
        run = canvas.beginText(x, y - size * face.descent / 1000)
        run.setFont(font, size)
        run.setTextRenderMode(3)
        run.setHorizScale(100 * width / advance)
        run.textOut(value)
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
            pixels, w, h = _scan(source.pages[index])
            words = _words(pages[index], w, h)
            canvas.setPageSize((w, h))
            canvas.drawImage(ImageReader(pixels), 0, 0, w, h)
            _layer(canvas, words, font)
            canvas.showPage()
        canvas.save()
    return output.getvalue()
