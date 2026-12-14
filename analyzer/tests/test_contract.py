import unittest
from copy import deepcopy

from analyzer_core.contract import (
    ANALYSIS_SCHEMA, DOCUMENT_TYPES, ContractError, extract_pages, validate_analysis,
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
        self.answer = {"documents": [self.contract, self.act], "review_items": []}

    def test_example_does_not_change(self):
        before = deepcopy(self.answer)
        self.assertIsNone(validate_analysis(self.answer, self.pages))
        self.assertEqual(self.answer, before)

    def test_schema(self):
        fields = ANALYSIS_SCHEMA["properties"]
        document = fields["documents"]["items"]
        for schema in (ANALYSIS_SCHEMA, document, fields["review_items"]["items"]):
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertEqual(document["properties"]["type"]["enum"], [*DOCUMENT_TYPES, None])

    def test_ranges(self):
        for first, last in ((0, 2), (2, 2), (1, 0), (1, 1), (1, 3), (1, 4), (True, 2), (1, 2.0)):
            self.contract.update({"from": first, "to": last})
            with self.subTest(first=first, last=last), self.assertRaises(ContractError):
                validate_analysis(self.answer, self.pages)
        with self.assertRaises(ContractError):
            validate_analysis({"documents": [self.contract | {"to": 2}], "review_items": []}, self.pages)

    def test_table_page_numbers_are_original_and_ordered(self):
        for nums in ([], [1], [2], [4], [3, 3], [3.0], ["3"], None):
            self.act["table_pages"] = nums
            with self.subTest(nums=nums), self.assertRaises(ContractError):
                validate_analysis(self.answer, self.pages)
        self.act["table_pages"] = [3]
        self.contract["content_type"] = "table"
        for nums in ([], [True], [2, 1], [1, 1]):
            self.contract["table_pages"] = nums
            with self.subTest(nums=nums), self.assertRaises(ContractError):
                validate_analysis(self.answer, self.pages)
        self.contract["table_pages"] = [1, 2]
        validate_analysis(self.answer, self.pages)
        self.contract["content_type"] = "text"
        with self.assertRaises(ContractError):
            validate_analysis(self.answer, self.pages)

    def test_review_must_address_blank_pages_and_unknown_types(self):
        self.pages[1]["text"] = " \n"
        self.act["type"] = None
        for numbers in ([1], [2], [3]):
            self.answer["review_items"] = [{"pages": numbers, "reason": "Проверить"}]
            with self.subTest(numbers=numbers), self.assertRaises(ContractError):
                validate_analysis(self.answer, self.pages)
        self.answer["review_items"] = [{"pages": [2, 3], "reason": "Пустая страница и неизвестный тип"}]
        validate_analysis(self.answer, self.pages)

    def test_invalid_review_items(self):
        for numbers, reason in (([], "x"), ([0], "x"), ([4], "x"), ([True], "x"),
                                ([1], "   "), ([1], None), ("1", "x")):
            self.answer["review_items"] = [{"pages": numbers, "reason": reason}]
            with self.subTest(numbers=numbers, reason=reason), self.assertRaises(ContractError):
                validate_analysis(self.answer, self.pages)

    def test_strict_fields_and_safe_errors(self):
        extra = {"sensitive": "private"}
        for value in (None, [], self.answer | extra, {"documents": []},
                      self.answer | {"documents": None}, self.answer | {"review_items": 0},
                      self.answer | {"review_items": [{"pages": [1], "reason": "x", **extra}]},
                      *[self.answer | {"documents": [self.contract | change, self.act]}
                        for change in (extra, {"type": "private"}, {"content_type": None})]):
            with self.subTest(answer=value), self.assertRaises(ContractError) as error:
                validate_analysis(value, self.pages)
            self.assertEqual(str(error.exception), error.exception.code)
            self.assertNotIn("sensitive", str(error.exception))
            self.assertNotIn("private", str(error.exception))


if __name__ == "__main__":
    unittest.main()
