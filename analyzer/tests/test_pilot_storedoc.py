from contextlib import redirect_stderr, redirect_stdout
import io
import unittest
from unittest.mock import Mock, patch

from analyzer_core.contract import ContractError
from pilot_storedoc import run
from pilot import SAMPLE


class SourceTest(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.db.command.return_value = {"authInfo": {"authenticatedUserRoles": [
            {"db": "automationdocs", "role": "read"}
        ]}}
        self.db.sources.find_one.return_value = {"file": {"sha256": "a" * 64}}
        self.db.ocr_results.find_one.return_value = SAMPLE

    @patch("pilot_storedoc.analyze")
    def test_check_does_not_send_text(self, analyze):
        with redirect_stdout(io.StringIO()) as out:
            run(self.db, 1, "folder", None)
        self.assertIn("pages 3", out.getvalue())
        self.assertNotIn("Ромашка", out.getvalue())
        analyze.assert_not_called()
        query = self.db.ocr_results.find_one.call_args.args[0]
        self.assertEqual(query["source_sha256"], "a" * 64)
        self.assertEqual(query["_id"], 1)
        for key in ("analysis", "status"):
            self.assertEqual(query[key], {"$exists": False})

    @patch("pilot_storedoc.analyze")
    def test_unavailable_or_incomplete_ocr_never_sent(self, analyze):
        for result in (None, SAMPLE | {"page_count": 4}, SAMPLE | {"pages": [{}]*3}):
            self.db.ocr_results.find_one.return_value = result
            with self.assertRaises(ContractError):
                run(self.db, 1, "folder", "dummy")
        analyze.assert_not_called()

    @patch("pilot_storedoc.analyze")
    def test_bad_role(self, analyze):
        self.db.command.return_value["authInfo"]["authenticatedUserRoles"][0]["role"] = "readWrite"
        with self.assertRaises(ContractError):
            run(self.db, 1, "folder", "dummy")
        self.db.sources.find_one.assert_not_called()
        analyze.assert_not_called()

    @patch("pilot_storedoc.analyze")
    def test_only_safe_summary_in_stdout(self, analyze):
        doc = {"from": 1, "to": 3, "category": "contracts", "type": "contract",
               "content_type": "text", "table_pages": [], "title": "private",
               "counterparty": "private", "document_date": None}
        analyze.return_value = ({"documents": [doc], "review_items": [{"pages":[2], "reason":"private"}]},
                                {"inputTextTokens": 10, "completionTokens": 20, "totalTokens": 30})
        with (redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as console,
              patch.object(console, "isatty", return_value=True)):
            run(self.db, 1, "folder", "dummy")
        analyze.assert_called_once_with(SAMPLE, "folder", "dummy")
        self.assertIn("private", console.getvalue())
        self.assertNotIn("private", out.getvalue())
        self.assertIn("Analysis complete", out.getvalue())
        self.assertEqual(len(self.db.mock_calls), 3)

        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as log:
            run(self.db, 1, "folder", "dummy")
        self.assertNotIn("private", out.getvalue())
        self.assertEqual(log.getvalue(), "")
        self.assertIn("Review pages [[2]]", out.getvalue())
