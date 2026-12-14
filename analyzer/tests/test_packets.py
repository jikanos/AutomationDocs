"""Synthetic procurement packet. No archived text or document identifiers."""

import unittest
from copy import deepcopy
from unittest.mock import patch

from analyzer_core.ai_studio import analyze, make_body
from analyzer_core.contract import CATEGORY_BY_TYPE, build_analysis, extract_pages
from test_ai_studio import response


def doc(start, end, kind, tables=()):
    return {
        "from": start, "to": end, "type": kind, "title": None, "counterparty": None,
        "document_date": None, "content_type": "mixed" if tables else "text",
        "table_pages": list(tables),
    }


class PacketTests(unittest.TestCase):
    def setUp(self):
        self.raw = [{"fullText": title} for title in (
            "Приложение 1 к договору. Спецификация\nТовар | Цена",
            "Приложение 2. Обоснование начальной цены контракта\nМетод\nСпособ расчёта",
            "Приложение 3. Декларация о соответствии участника закупки требованиям",
            "Продолжение декларации и подпись.",
            "Акт приёма-передачи\n(наименование или Ф.И.О.), именуем_ поставщиком\n"
            "(Наименование или Ф. И. О.), именуем_ получателем\nНаименование | Количество",
            "Договор. К договору прилагается спецификация и декларация участника закупки.",
            "Подписи сторон.",
        )]
        self.pages = extract_pages(self.raw)
        self.answer = {"documents": [
            doc(1, 1, "specification", [1]), doc(2, 2, "price_justification", [2]),
            doc(3, 4, "bidder_declaration"), doc(5, 5, "handover_act", [5]),
            doc(6, 7, "contract"),
        ], "review_items": []}

    def test_allowed_types_in_prompt_schema_and_categories(self):
        body = make_body("test", self.pages)
        prompt = body["messages"][0]["text"]
        docs = body["jsonSchema"]["schema"]["properties"]["documents"]
        codes = docs["items"]["properties"]["type"]["enum"]
        for code in ("price_justification", "bidder_declaration", "appendix", "conformity_declaration"):
            self.assertIn(code, codes)
            self.assertIn(code, prompt)
            self.assertEqual(CATEGORY_BY_TYPE[code], "permits" if code == "conformity_declaration" else "contracts")

    @patch("analyzer_core.ai_studio.urlopen")
    def test_packet_and_blank_template(self, send):
        send.return_value = response(self.answer)
        record = {"_id": 9, "model": "page", "page_count": len(self.raw), "pages": self.raw}
        analysis, _ = analyze(record, "folder", "dummy")
        send.assert_called_once()
        docs = analysis["documents"]
        self.assertEqual([d["category"] for d in docs], ["contracts"] * 3 + ["transactions", "contracts"])
        self.assertEqual([d["table_pages"] for d in docs], [[1], [2], [], [5], []])
        self.assertIn("Обоснование", docs[1]["filename"])
        self.assertIn("Декларация участника", docs[2]["filename"])
        self.assertTrue(docs[3]["filename"].endswith("S9-P5 — Без даты.pdf"))
        self.assertEqual([item["pages"] for item in analysis["review_items"]], [[5]])

    def test_missing_reviews_are_added_only_to_uncovered_documents(self):
        for d in self.answer["documents"][1:3]:
            d["type"] = "other"
        self.answer["review_items"] = [{"pages": [2], "reason": "Уточнить вид документа"}]
        before = deepcopy(self.answer)
        result = build_analysis(9, self.answer, self.pages)
        self.assertEqual(self.answer, before)
        self.assertEqual([r["pages"] for r in result["review_items"]], [[2], [3, 4], [5]])
        self.assertEqual(result["documents"][2]["type"], "other")

    def test_review_preserves_suspect_values_without_silent_correction(self):
        self.answer["documents"][3].update(counterparty="ООО Пример", document_date="2025-01-03")
        result = build_analysis(9, self.answer, self.pages)
        self.assertEqual(result["documents"][3]["document_date"], "2025-01-03")
        self.assertEqual([r["pages"] for r in result["review_items"]], [[5]])

    def test_template_flag_does_not_duplicate_a_model_review(self):
        self.answer["review_items"] = [{"pages": [5], "reason": "Образец акта"}]
        self.assertEqual(build_analysis(9, self.answer, self.pages)["review_items"], self.answer["review_items"])

    def test_signature_placeholders_alone_are_not_a_blank_form(self):
        self.pages[4]["text"] = "Акт № 5. Исполнитель ООО Пример. Подпись ____ / Подпись ____"
        self.assertEqual(build_analysis(9, self.answer, self.pages)["review_items"], [])

    def test_unrelated_review_does_not_hide_another_reason(self):
        self.answer["documents"][2]["type"] = "other"
        self.answer["review_items"] = [{"pages": [4, 5], "reason": "Плохо читается подпись"}]
        reviews = build_analysis(9, self.answer, self.pages)["review_items"]
        self.assertEqual([r["pages"] for r in reviews], [[4, 5], [3, 4], [5]])

    def test_header_date_overlap_requires_review_only_when_it_matches(self):
        self.pages[0]["text"] = "7\nПриложение № 2 к контракту\nот «04 » 03. 2025 г.\nСпецификация"
        self.pages[1]["text"] = "Приложение к договору № 5 от 4.3.2025\nРасчёт"
        self.pages[2]["text"] = "Декларация. См. приложение к договору от 04.03.2025"
        docs = self.answer["documents"]
        for d in docs[:3]:
            d["document_date"] = "2025-03-04"
        before = deepcopy(self.answer)
        reviews = build_analysis(9, self.answer, self.pages)["review_items"]
        self.assertEqual([r["pages"] for r in reviews], [[1], [2], [5]])
        self.assertEqual(self.answer, before)
        docs[0]["document_date"] = "2025-04-03"
        docs[1]["document_date"] = None
        self.assertEqual([r["pages"] for r in build_analysis(9, self.answer, self.pages)["review_items"]], [[5]])

    def test_possible_missed_price_table_is_reviewed_without_rewriting(self):
        self.pages[1]["text"] = ("Обоснование цены\nОбоснование метода\nОбоснование расчёта\n"
                                 "Метод сравнения\nСумма расчета, руб.\n100")
        self.answer["documents"][1].update(content_type="text", table_pages=[])
        self.answer["review_items"] = [{"pages": [2], "reason": "Уточнить дату контракта"}]
        result = build_analysis(9, self.answer, self.pages)
        self.assertEqual(result["documents"][1]["table_pages"], [])
        self.assertIn("таблицы", result["review_items"][1]["reason"])
        self.assertEqual(result["review_items"][1]["pages"], [2])
        self.answer["documents"][1].update(content_type="mixed", table_pages=[2])
        self.assertEqual(len(build_analysis(9, self.answer, self.pages)["review_items"]), 2)

    def test_plain_price_justification_is_not_always_a_table(self):
        self.pages[1]["text"] = "Обоснование цены\nПо данным поставщика сумма расчёта равна 200 руб."
        self.answer["documents"][1].update(content_type="text", table_pages=[])
        self.assertEqual([r["pages"] for r in build_analysis(9, self.answer, self.pages)["review_items"]], [[5]])
