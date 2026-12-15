"""Synthetic procurement packet. No archived text or document identifiers."""

import json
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
        ]}

    def test_allowed_types_in_prompt_schema_and_categories(self):
        body = make_body("test", self.pages)
        prompt = body["messages"][0]["content"]
        docs = body["response_format"]["json_schema"]["schema"]["properties"]["documents"]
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
        self.assertNotIn("review_items", analysis)
        self.assertEqual(self.answer, json.loads(analysis["raw_response"]))

    def test_no_generated_reviews_for_ambiguous_documents(self):
        self.answer["documents"][2]["type"] = "other"
        self.answer["documents"][3].update(counterparty="ООО Пример", document_date="2025-01-03")
        self.answer["documents"][1].update(content_type="text", table_pages=[])
        before = deepcopy(self.answer)
        result = build_analysis(9, self.answer, self.pages)
        self.assertEqual(self.answer, before)
        self.assertEqual(result["documents"][1]["table_pages"], [])
        self.assertEqual(result["documents"][2]["type"], "other")
        self.assertEqual(result["documents"][3]["document_date"], "2025-01-03")
        self.assertNotIn("review_items", result)
