from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
import json

import compare_models as pilot
from pilot import SAMPLE, check_sample


def completion():
    docs = [
        dict({"from": 1, "to": 2}, type="contract", title="Договор", counterparty="ООО Ромашка",
             document_date="2026-12-14", content_type="text", table_pages=[]),
        dict({"from": 3, "to": 3}, type="act", title="Акт", counterparty=None,
             document_date=None, content_type="mixed", table_pages=[3]),
    ]
    return {"choices": [{"message": {"content": json.dumps({"documents": docs})}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}


class CompareTests(TestCase):
    def setUp(self):
        self.pages = pilot.prepare_pages(SAMPLE)

    def test_read_only_filtered(self):
        db = Mock()
        db.command.return_value = {"authInfo": {"authenticatedUserRoles": [
            {"db": "automationdocs", "role": "read"}]}}
        db.sources.find_one.return_value = {"file": {"sha256": "a"*64}}
        db.ocr_results.find_one.return_value = SAMPLE
        self.assertEqual(pilot.read_filtered(db, 1), self.pages)
        query, fields = db.ocr_results.find_one.call_args.args
        self.assertEqual(query["analysis.completion_status"], {"$in": [pilot.FILTERED, "content_filter"]})
        self.assertEqual(query["analysis.documents"], {"$size": 0})
        self.assertEqual(query["source_sha256"], "a"*64)
        self.assertFalse(any(k.startswith("analysis") for k in fields))
        self.assertEqual(len(db.mock_calls), 3)
        db.ocr_results.find_one.return_value = None
        with self.assertRaises(pilot.ContractError):
            pilot.read_filtered(db, 1)
        db.command.return_value["authInfo"]["authenticatedUserRoles"][0]["role"] = "readWrite"
        with self.assertRaises(pilot.ContractError):
            pilot.read_filtered(db, 1)

    @patch("compare_models.build_opener")
    def test_two_requests_same_input_and_schema(self, opener):
        opened = opener.return_value.open
        opened.return_value.__enter__.return_value.read.return_value = json.dumps(completion()).encode()
        out = list(pilot.compare(1, self.pages, "folder", "dummy"))
        self.assertEqual(opened.call_count, 2)
        requests = [c.args[0] for c in opened.call_args_list]
        bodies = [json.loads(r.data) for r in requests]
        self.assertNotEqual(bodies[0].pop("model"), bodies[1].pop("model"))
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(bodies[0]["reasoning_effort"], "none")
        self.assertEqual(bodies[0]["response_format"]["json_schema"]["schema"], pilot.ANALYSIS_SCHEMA)
        for request in requests:
            self.assertEqual(request.full_url, pilot.ENDPOINT)
            self.assertEqual(request.get_header("X-data-logging-enabled"), "false")
        self.assertTrue(all(r["coverage"] for r in out))
        self.assertEqual([r["rub_estimate"] for r in out], [0.23, 0.35])
        self.assertNotIn("Ромашка", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("dummy", str(out))
        fixture = json.loads(completion()["choices"][0]["message"]["content"])
        self.assertEqual(check_sample(pilot.build_analysis(1, fixture, self.pages)), [])

    @patch("compare_models.complete")
    def test_no_retry_or_error_body(self, call):
        call.side_effect = [URLError("private"), completion()]
        rows = list(pilot.compare(1, self.pages, "folder", "dummy"))
        self.assertEqual(call.call_count, 2)
        self.assertEqual([r["result"] for r in rows], ["network_error", "parsed"])
        self.assertNotIn("private", str(rows))

    def test_failed_or_incomplete_response(self):
        for reason, text, expected in [
            ("content_filter", "", "refused"), ("stop", "{", "invalid_json"),
            ("stop", '{"documents":[]}', "no_valid_documents"), ("length", "{}", "truncated"),
        ]:
            response = {"choices": [{"finish_reason": reason, "message": {"content": text}}]}
            item = pilot.summarize(1, self.pages, next(iter(pilot.MODELS)), response)
            self.assertEqual(item["result"], expected)

    def test_markdown_matches_the_cloud_parser(self):
        reply = completion()
        msg = reply["choices"][0]["message"]
        msg["content"] = "```json\n" + msg["content"] + "\n```"
        summary = pilot.summarize(1, self.pages, next(iter(pilot.MODELS)), reply)
        self.assertEqual(summary["result"], "parsed")
        self.assertTrue(summary["coverage"])

    def test_gap_in_result(self):
        item = pilot.summarize(1, self.pages + [{"page": 4, "text": "blank"}],
                               next(iter(pilot.MODELS)), completion())
        self.assertFalse(item["coverage"])
