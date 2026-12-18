"""Synthetic pages only. Set PDF_PILOT_FONT to a TTF with Cyrillic glyphs."""

import os
import unittest
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader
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

    def test_existing_text_annotations_rotation(self):
        for op in [lambda c: c.drawString(2, 4, "text"),
                   lambda c: c.textAnnotation("note", Rect=(5, 5, 10, 10)),
                   lambda c: c.setPageRotation(90)]:
            self.source, self.pages = _example(self.font, op)
            with self.assertRaisesRegex(ValueError, "unsupported_page"):
                self.build()


if __name__ == "__main__":
    unittest.main()
