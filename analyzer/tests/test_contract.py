import unittest
from copy import deepcopy

from analyzer_core.contract import (
    ANALYSIS_SCHEMA, DOCUMENT_TYPES, ContractError, extract_pages, build_analysis,
)


class ExtractionTests(unittest.TestCase):
    def test_text_fallbacks_and_blank_pages_keep_order(self):
        raw = [
            {"fullText": "Договор\nПодписи", "blocks": [{"lines": [{"text": "duplicate"}]}]},
            {},
            {"full_text": "Акт", "width": 765},
            {"fullText": "", "blocks": [
                {"lines": [{"text": "Цена", "words": [{"text": "duplicate"}]}, {}]},
                {"lines": [{"text": "  ", "words": [{"text": "Итого"}, {"text": "500"}]}]},
            ]},
        ]
        original = deepcopy(raw)
        self.assertEqual(extract_pages(raw), [
            {"page": 1, "text": "Договор\nПодписи"},
            {"page": 2, "text": ""},
            {"page": 3, "text": "Акт"},
            {"page": 4, "text": "Цена\n\nИтого 500"},
        ])
        self.assertEqual(raw, original)

    def test_bad_ocr(self):
        for raw in (None, [], [None], [{"fullText": 1}], [{"blocks": "bad"}],
                    [{"blocks": [{"lines": [{"words": [None]}]}]}]):
            with self.subTest(raw=raw), self.assertRaises(ContractError):
                extract_pages(raw)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.pages = extract_pages([{"fullText": text} for text in ("Договор", "Подписи", "Акт")])
        self.contract = {"title": "Договор", "counterparty": None, "document_date": None, "from": 1, "to": 2, "type": "contract", "content_type": "text", "table_pages": []}
        self.act = {"title": "Акт", "counterparty": None, "document_date": None, "from": 3, "to": 3, "type": "act", "content_type": "mixed", "table_pages": [3]}
        self.answer = {"documents": [self.contract, self.act]}

    def test_only_documents_in_output_schema(self):
        fields = ANALYSIS_SCHEMA["properties"]
        self.assertEqual(list(fields), ["documents"])
        document = fields["documents"]["items"]
        for schema in (ANALYSIS_SCHEMA, document):
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertEqual(document["properties"]["type"]["enum"], [*DOCUMENT_TYPES, None])

    def test_extended_catalog_category_and_default_filename(self):
        examples = {
            "education": ("safety_briefing_log", "attendance_log", "exam_admission_sheet",
                          "certificate_issuance_sheet", "certificate_register", "group_cover_sheet"),
            "personal_documents": ("passport", "snils", "identity_card"),
            "travel": ("boarding_pass", "itinerary_receipt", "emd_receipt"),
            "service_materials": ("signature_image", "logo", "technical_attachment"),
        }
        for category, kinds in examples.items():
            for kind in kinds:
                with self.subTest(kind=kind):
                    item = self.contract | {"type": kind, "title": None}
                    result = build_analysis(8, {"documents": [item]}, self.pages)
                    doc = result["documents"][0]
                    self.assertEqual((doc["type"], doc["category"]), (kind, category))
                    self.assertNotEqual(doc["title"], "Документ")
                    self.assertEqual(doc["filename"], f'{doc["title"]} — S8-P1-2 — Без даты.pdf')

    def test_model_ranges_preserved_without_rejecting_other_documents(self):
        for first, last in ((0, 2), (2, 2), (1, 0), (1, 1), (1, 3), (1, 4), (1, 2.0)):
            self.contract.update({"from": first, "to": last})
            before = deepcopy(self.answer)
            with self.subTest(first=first, last=last):
                doc, act = build_analysis(1, self.answer, self.pages)["documents"]
                self.assertEqual((doc["from"], doc["to"]), (first, last))
                self.assertIsNotNone(act["filename"])
                self.assertEqual(self.answer, before)

    def test_no_autocorrection_or_reviews_for_tables(self):
        for nums in ([], [1], [4], [3, 3], [3.0], ["3"], None, [3, 2]):
            self.act["table_pages"] = nums
            result = build_analysis(1, self.answer, self.pages)
            self.assertEqual(set(result), {"documents"})
            self.assertEqual(result["documents"][1]["table_pages"], nums)
            self.assertEqual(result["documents"][1]["content_type"], "mixed")

    def test_blank_page_and_unknown_type_do_not_require_reviews(self):
        self.pages[1]["text"] = " "
        self.act["type"] = None
        result = build_analysis(1, self.answer, self.pages)
        self.assertEqual(len(result["documents"]), 2)
        self.assertIsNone(result["documents"][1]["category"])
        self.assertNotIn("review_items", result)

    def test_partial_structure_does_not_inject_untrusted_fields(self):
        for answer in (None, "x", [], {"documents": None}, {"documents": [42]}):
            self.assertEqual(build_analysis(1, answer, self.pages), {"documents": []})
        broken = {"type": {}, "title": [], "from": 2**64, "to": -1, "table_pages": [{"$op": 1}]}
        answer = {"documents": [broken, None, self.act], "review_items": [{"reason": "x"}]}
        result = build_analysis(1, answer, self.pages)
        self.assertEqual(set(result), {"documents"})
        first, second = result["documents"]
        self.assertIsNone(first["filename"])
        self.assertIsNone(first["from"])
        self.assertNotIn("$op", str(result))
        self.assertEqual(second["type"], "act")
