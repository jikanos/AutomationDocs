"""Synthetic pages only. Set PDF_PILOT_FONT to a TTF with Cyrillic glyphs."""

import os
import unittest
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject, StreamObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from documents.build_plan import prepare, render_drafts
from documents.pdf_pilot import build_pdf
from documents.tests.test_build_plan import fixture, part


def _font():
    candidates = [os.getenv("PDF_PILOT_FONT"), "DejaVuSans.ttf", "arial.ttf"]
    for path in filter(None, candidates):
        try:
            return Path(ImageFont.truetype(path, 16).path)
        except OSError:
            pass
    raise unittest.SkipTest("Set PDF_PILOT_FONT to a Cyrillic TrueType font")


def _example(font, extra=None):
    data = BytesIO()
    canvas = Canvas(data, pagesize=(160, 100), invariant=True)
    canvas.setTitle("discard_me")
    pages = []
    for value in ("Первый", "Второй", "Третий"):
        image = Image.new("RGB", (320, 200), "white")
        draw = ImageDraw.Draw(image)
        words = []
        for x, word in [(12, value), (144, "лист")]:
            face = ImageFont.truetype(font, 24)
            draw.text((x, 20), word, fill="black", font=face)
            left, top, right, bottom = draw.textbbox((x, 20), word, font=face)
            points = [(left, top), (right, top), (right, bottom), (left, bottom)]
            box = {"vertices": [{"x": str(a), "y": str(b)} for a, b in points]}
            words.append({"text": word, "boundingBox": box})
        pages.append({"width": "320", "height": "200", "angle": "ANGLE_0",
                      "fullText": value + " лист", "blocks": [{"lines": [{"words": words}]}]})
        canvas.drawImage(ImageReader(image), 0, 0, 160, 100)
        if extra:
            extra(canvas)
        canvas.showPage()
    canvas.save()
    return data.getvalue(), pages


def _rotated_scan(source, degrees, *, comment=False):
    """Turn the displayed pixels back into native scan coordinates before setting /Rotate."""
    writer = PdfWriter()
    writer.add_metadata({"/Title": "discard_me"})
    streams = []
    for page in PdfReader(BytesIO(source)).pages:
        image = page.images[0].image.rotate(degrees, expand=True)
        jpeg = BytesIO()
        image.save(jpeg, "JPEG", quality=95)
        data = jpeg.getvalue()
        if comment:
            # Legal COM segment after the compressed scan, before EOI.
            data = data[:-2] + b"\xff\xfe\x00\x0cdiscard_me" + data[-2:]
        streams.append(data)
        obj = StreamObject()
        obj.set_data(streams[-1])
        obj.update({
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Filter"): NameObject("/DCTDecode"),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/Width"): NumberObject(image.width),
            NameObject("/Height"): NumberObject(image.height),
        })
        w, h = image.width // 2, image.height // 2
        out = writer.add_blank_page(w, h)
        out.rotation = degrees
        out["/Resources"][NameObject("/XObject")] = DictionaryObject({
            NameObject("/Im0"): writer._add_object(obj)
        })
        ops = StreamObject()
        ops.set_data(f"q {w} 0 0 {h} 0 0 cm /Im0 Do Q".encode("ascii"))
        out[NameObject("/Contents")] = writer._add_object(ops)
    data = BytesIO()
    writer.write(data)
    return data.getvalue(), streams


def _pixels(data, index):
    with pdfium.PdfDocument(data) as doc:
        page = doc[index]
        return page.render(scale=2).to_pil().convert("RGB").tobytes()


class PdfPilotTest(unittest.TestCase):
    def setUp(self):
        self.font = _font()
        self.source, self.pages = _example(self.font)

    def build(self, first=2, last=2):
        return build_pdf(self.source, self.pages, first, last, self.font)

    def test_inclusive_range_and_hidden_cyrillic(self):
        output = self.build(2, 3)
        result = PdfReader(BytesIO(output), strict=True)
        self.assertEqual(len(result.pages), 2)
        self.assertNotIn(b"discard_me", output)
        for i, label in enumerate(["Второй", "Третий"]):
            page = result.pages[i]
            self.assertEqual(page.extract_text().split(), [label, "лист"])
            self.assertEqual(_pixels(output, i), _pixels(self.source, i + 1))
            self.assertEqual(len(page.images), 1)
        self.assertEqual(output, self.build(2, 3))

    def test_single_page(self):
        result = PdfReader(BytesIO(self.build()))
        self.assertEqual(len(result.pages), 1)
        self.assertEqual(result.pages[0].extract_text().split(), ["Второй", "лист"])

    def test_word_positions(self):
        with pdfium.PdfDocument(self.build()) as doc:
            page = doc[0]
            text = page.get_textpage()
            # OCR pixels are twice the size in points and have the opposite y axis.
            for word in self.pages[1]["blocks"][0]["lines"][0]["words"]:
                a, _, b, _ = word["boundingBox"]["vertices"]
                rect = (int(a["x"])/2, 100-int(b["y"])/2, int(b["x"])/2, 100-int(a["y"])/2)
                self.assertEqual(text.get_text_bounded(*rect).strip(), word["text"])

    def test_card_text_and_pdf_follow_the_same_correction(self):
        args = fixture(self.source, self.pages)
        plan = prepare(*args, corrected=[part(1, 1), part(2, 3)])
        drafts = list(render_drafts(plan, self.source, self.font))
        self.assertEqual(len(drafts), 2)
        card, pdf = drafts[1]
        self.assertEqual(card["source_pages"], {"from": 2, "to": 3})
        self.assertEqual(card["text"], "Второй лист\fТретий лист")
        self.assertEqual(card["analysis_revision_id"], plan.analysis_revision_id)
        self.assertEqual(card["file"]["size_bytes"], len(pdf))
        self.assertEqual(card["file"]["page_count"], 2)
        self.assertEqual(pdf, self.build(2, 3))
        with self.assertRaisesRegex(ValueError, "source_hash_mismatch"):
            list(render_drafts(plan, self.source + b"bad", self.font))

    def test_bad_range_and_count(self):
        for pair in [(0, 1), (2, 1), (3, 4), (True, 1), (1, 2.0)]:
            with self.assertRaisesRegex(ValueError, "invalid_range"):
                self.build(*pair)
        self.pages.pop()
        with self.assertRaisesRegex(ValueError, "page_count_mismatch"):
            self.build()

    def test_incomplete_ocr(self):
        words = self.pages[1]["blocks"][0]["lines"][0]["words"]
        words.pop()
        with self.assertRaisesRegex(ValueError, "incomplete_ocr"):
            self.build()
        words.clear()
        with self.assertRaisesRegex(ValueError, "incomplete_ocr"):
            self.build()

    def test_non_horizontal_and_outside(self):
        self.pages[1]["angle"] = "ANGLE_90"
        with self.assertRaisesRegex(ValueError, "unsupported_ocr"):
            self.build()
        self.pages[1].pop("angle")
        points = self.pages[1]["blocks"][0]["lines"][0]["words"][0]["boundingBox"]["vertices"]
        points[1]["x"] = points[2]["x"] = 321
        with self.assertRaisesRegex(ValueError, "invalid_box"):
            self.build()

    def test_line_text_fallback_must_match_words(self):
        page = self.pages[1]
        del page["fullText"]
        page["blocks"][0]["lines"][0]["text"] = "Второй лист без пропусков"
        with self.assertRaisesRegex(ValueError, "incomplete_ocr"):
            self.build()

    def test_pinned_input(self):
        args = fixture(self.source, self.pages)
        before = prepare(*args)
        after = prepare(*args, corrected=[part(1, 1), part(2, 3)])
        with self.assertRaisesRegex(ValueError, "unexpected_snapshot_digest"):
            list(render_drafts(after, self.source, self.font,
                               expected_revision_id=before.analysis_revision_id))

    def test_rotation_and_jpeg_preservation(self):
        annotation = self.pages[1]
        annotation["rotate"] = annotation.pop("angle")
        words = annotation["blocks"][0]["lines"][0]["words"]
        # One box runs clockwise, the other counterclockwise from the same corner.
        vertices = words[0]["boundingBox"]["vertices"]
        vertices[1:] = reversed(vertices[1:])
        for degrees in (0, 90, 180, 270):
            with self.subTest(rotation=degrees):
                source, streams = _rotated_scan(self.source, degrees)
                output = build_pdf(source, self.pages, 2, 2, self.font)
                page = PdfReader(BytesIO(output), strict=True).pages[0]
                self.assertEqual(page.rotation, degrees)
                self.assertEqual(page.extract_text().split(), ["Второй", "лист"])
                self.assertEqual(_pixels(output, 0), _pixels(source, 1))
                objects = page["/Resources"]["/XObject"]
                self.assertEqual(len(objects), 1)
                # Compare JPEG bytes after decoding any outer ASCII85 wrapper.
                self.assertEqual(next(iter(objects.values())).get_object().get_data(), streams[1])
                self.assertNotIn(b"discard_me", output)
                with pdfium.PdfDocument(output) as doc:
                    self.assertEqual(len(doc), 1)
                    rendered = doc[0]
                    text = rendered.get_textpage()
                    bitmap = rendered.render(scale=2)
                    self.assertEqual((bitmap.width, bitmap.height), (320, 200))
                    mapper = bitmap.get_posconv(rendered)
                    for word in words:
                        a, _, b, _ = word["boundingBox"]["vertices"]
                        x1, y1 = mapper.to_page(int(a["x"]), int(a["y"]))
                        x2, y2 = mapper.to_page(int(b["x"]), int(b["y"]))
                        rect = min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
                        self.assertEqual(text.get_text_bounded(*rect).strip(), word["text"])
                        self.assertIsNotNone(text.search(word["text"]).get_next())

    def test_jpeg_comment_is_not_copied(self):
        source, streams = _rotated_scan(self.source, 270, comment=True)
        self.assertIn(b"discard_me", streams[1])
        output = build_pdf(source, self.pages, 2, 2, self.font)
        page = PdfReader(BytesIO(output), strict=True).pages[0]
        objects = page["/Resources"]["/XObject"]
        image = next(iter(objects.values())).get_object()
        self.assertNotIn(b"discard_me", image.get_data())
        self.assertEqual(page.rotation, 270)
        self.assertEqual(page.extract_text().split(), ["Второй", "лист"])

    def test_distorted_and_duplicate_vertices(self):
        pts = self.pages[1]["blocks"][0]["lines"][0]["words"][0]["boundingBox"]["vertices"]
        for bad in (dict(pts[1], y=int(pts[1]["y"]) + 1), pts[0]):
            pts[1] = bad
            with self.assertRaisesRegex(ValueError, "invalid_box"):
                self.build()

    def test_ocr_rotation_is_independent_of_pdf_rotation(self):
        self.pages[1]["rotate"] = "ANGLE_270"
        with self.assertRaisesRegex(ValueError, "unsupported_ocr"):
            self.build()

    def test_existing_text_annotations(self):
        for op in [lambda c: c.drawString(2, 4, "text"),
                   lambda c: c.textAnnotation("note", Rect=(5, 5, 10, 10))]:
            self.source, self.pages = _example(self.font, op)
            with self.assertRaisesRegex(ValueError, "unsupported_page"):
                self.build()


if __name__ == "__main__":
    unittest.main()
