from copy import deepcopy
from pathlib import Path
import unittest

from analyzer_core.contract import (
    CATEGORIES, CATEGORY_BY_TYPE, ContractError, build_analysis, extract_pages,
)
from analyzer_core.filenames import MAX_NAME_BYTES, pdf_filename


class FilenameTests(unittest.TestCase):
    def test_document_types_guide_matches_catalog(self):
        guide = (Path(__file__).resolve().parents[1] / "DOCUMENT_TYPES.md").read_text(encoding="utf-8")
        for code, group in CATEGORIES.items():
            self.assertIn(f'| {group["label"]} | `{code}` | {len(group["types"])} |', guide)
            section = guide.split(f'## {group["label"]} (`{code}`)', 1)[1].split("\n## ", 1)[0]
            rows = [line for line in section.splitlines() if line.startswith("| ") and "`" in line]
            self.assertCountEqual(rows, [f"| {label} | `{kind}` |" for kind, label in group["types"].items()])

    def setUp(self):
        self.pages = extract_pages([{"fullText": "Акт"}, {"fullText": "Подписи"}])
        self.doc = {"from": 1, "to": 2, "title": "Акт № 17/26", "type": "act",
                    "counterparty": "ООО  Ромашка", "content_type": "text",
                    "table_pages": [], "document_date": "2026-12-14"}
        self.answer = {"documents": [self.doc]}

    def test_category_map(self):
        kinds = [t for group in CATEGORIES.values() for t in group["types"]]
        self.assertEqual(len(CATEGORIES), 13)
        self.assertEqual(len(kinds), len(set(kinds)))
        self.assertEqual(len(kinds), 81)
        self.assertEqual(CATEGORY_BY_TYPE["staff_schedule"], "hr")
        self.assertEqual(CATEGORY_BY_TYPE["license"], "permits")
        self.assertEqual(CATEGORY_BY_TYPE["letter"], "correspondence")
        self.assertEqual(CATEGORY_BY_TYPE["charter"], "administration")

    def test_personal_filenames_only_use_the_catalog_label_and_suffix(self):
        for kind, label in CATEGORIES["personal_documents"]["types"].items():
            with self.subTest(kind=kind):
                fields = self.doc | {"type": kind, "title": "Образец № 0000", "counterparty": "Тестовое имя"}
                doc = build_analysis(9, {"documents": [fields]}, self.pages)["documents"][0]
                self.assertEqual(doc["filename"], f"{label} — S9-P1-2 — 2026-12-14.pdf")
                self.assertEqual(doc["title"], fields["title"])
                self.assertEqual(doc["counterparty"], fields["counterparty"])

    def test_enrichment(self):
        before = deepcopy(self.answer)
        result = build_analysis(1046, self.answer, self.pages)["documents"][0]
        self.assertEqual(result["title"], "Акт № 17/26")
        self.assertEqual(result["category"], "transactions")
        self.assertEqual(result["counterparty"], "ООО Ромашка")
        self.assertEqual(result["filename"], "Акт № 17-26 — ООО Ромашка — S1046-P1-2 — 2026-12-14.pdf")
        self.assertEqual(self.answer, before)
        self.assertEqual(result, build_analysis(1046, self.answer, self.pages)["documents"][0])

    def test_fallbacks(self):
        self.doc.update(title=None, counterparty=None, document_date=None, type="payment_invoice")
        result = build_analysis(7, self.answer, self.pages)["documents"][0]
        self.assertEqual(result["filename"], "Счёт на оплату — S7-P1-2 — Без даты.pdf")
        for value in ("other", None):
            self.doc["type"] = value
            result = build_analysis(7, self.answer, self.pages)["documents"][0]
            self.assertIs(result["category"], value)
            self.assertEqual(result["filename"], "Документ — S7-P1-2 — Без даты.pdf")

    def test_untrusted_fields(self):
        for change in ({"category": "hr"}, {"filename": "other.pdf"}, {"title": 5},
                       {"title": "   "}, {"counterparty": 5}, {"counterparty": " "},
                       {"document_date": "2026-02-29"},
                       {"document_date": "14.12.2026"}, {"document_date": 0}):
            with self.subTest(change=change):
                doc = build_analysis(7, {"documents": [self.doc | change]}, self.pages)["documents"][0]
                self.assertEqual(doc["category"], "transactions")
                self.assertNotEqual(doc["filename"], "other.pdf")
                if "document_date" in change:
                    self.assertEqual(doc["document_date"], change["document_date"])
                    self.assertIsNone(doc["filename"])
        with self.assertRaises(ContractError):
            build_analysis(True, self.answer, self.pages)

    def test_no_path_or_control_characters(self):
        name = pdf_filename(11, 3, 3, '../..\\x:\tАкт № 7 / 3*?"<>|\u202e.pdf', None)
        self.assertNotRegex(name, r'[<>:"/\\|?*\x00-\x1f\u202e]')
        self.assertEqual(name.count(".pdf"), 1)
        self.assertTrue(name.endswith("S11-P3 — Без даты.pdf"))
        self.assertEqual(pdf_filename(1, 1, 1, "...", None), "Документ — S1-P1 — Без даты.pdf")

    def test_optional_counterparty_and_date(self):
        self.assertEqual(pdf_filename(9, 2, 2, "Акт", "2026-01-02"),
                         "Акт — S9-P2 — 2026-01-02.pdf")
        self.assertEqual(pdf_filename(9, 2, 2, "Акт", None, 'ООО "Мир"/Север'),
                         "Акт — ООО Мир-Север — S9-P2 — Без даты.pdf")
        self.assertEqual(pdf_filename(9, 2, 2, "Акт", None, '../\\*?'),
                         "Акт — S9-P2 — Без даты.pdf")

    def test_long_counterparty_does_not_hide_date_or_title(self):
        name = pdf_filename(1046, 12, 24, "Договор " * 120, "2024-02-29", "ООО Восход " * 120)
        self.assertLessEqual(len(name.encode("utf-8")), MAX_NAME_BYTES)
        self.assertTrue(name.startswith("Договор"))
        self.assertIn(" — ООО Восход", name)
        self.assertTrue(name.endswith(" — S1046-P12-24 — 2024-02-29.pdf"))

    def test_long_titles_and_distinct_ids(self):
        names = {pdf_filename(i, page, page, "Договор " * 100, "2024-02-29")
                 for i in (1, 2) for page in (1, 2)}
        self.assertEqual(len(names), 4)
        self.assertTrue(all(len(n.encode("utf-8")) <= MAX_NAME_BYTES for n in names))
