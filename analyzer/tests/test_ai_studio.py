import io
import json
import unittest
from copy import deepcopy
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from analyzer_core.ai_studio import ENDPOINT, analyze
from analyzer_core.contract import ANALYSIS_SCHEMA, ContractError
from pilot import SAMPLE, check_sample, main


def sample_reply():
    return {
        "documents": [
            {"from": 1, "to": 2, "type": "contract", "title": "Договор оказания услуг № 17/26",
             "counterparty": "ООО Ромашка", "document_date": "2026-12-14",
             "content_type": "text", "table_pages": []},
            {"from": 3, "to": 3, "type": "act", "title": "Акт оказанных услуг",
             "counterparty": None, "document_date": None, "content_type": "mixed", "table_pages": [3]},
        ],
        "review_items": [],
    }


def response(answer, status="ALTERNATIVE_STATUS_FINAL"):
    result = {
        "alternatives": [{"status": status, "message": {"text": json.dumps(answer)}}],
        "usage": {"inputTextTokens": "900", "completionTokens": "100", "totalTokens": "1000"},
    }
    return io.BytesIO(json.dumps({"result": result}).encode())


@patch("analyzer_core.ai_studio.urlopen")
class PilotTests(unittest.TestCase):
    def test_request_contains_only_numbered_text_and_no_secret_in_body(self, send):
        send.return_value = response(sample_reply())
        record = deepcopy(SAMPLE)
        record["pages"][0]["blocks"] = [{"text": "not for transmission"}]
        record["source_sha256"] = "not for transmission"
        before = deepcopy(record)
        result, usage = analyze(record, "folder", "dummy-key")
        self.assertEqual(record, before)
        send.assert_called_once()
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, ENDPOINT)
        self.assertEqual(request.get_method(), "POST")
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers["authorization"], "Api-Key dummy-key")
        self.assertEqual(headers["x-data-logging-enabled"], "false")
        self.assertNotIn(b"dummy-key", request.data)
        self.assertNotIn(b"not for transmission", request.data)
        body = json.loads(request.data)
        self.assertEqual(body["modelUri"], "gpt://folder/yandexgpt-5.1")
        self.assertEqual(body["jsonSchema"]["schema"], ANALYSIS_SCHEMA)
        self.assertEqual(json.loads(body["messages"][1]["text"]),
                         [{"page": i, "text": p["fullText"]} for i, p in enumerate(SAMPLE["pages"], 1)])
        self.assertEqual(usage["totalTokens"], 1000)
        self.assertEqual(check_sample(result), [])
        self.assertEqual(result["documents"][1]["category"], "transactions")
        self.assertTrue(result["documents"][0]["filename"].endswith("S1-P1-2 — 2026-12-14.pdf"))

    def test_timeout_never_resends_or_discloses_request_data(self, send):
        for error in (TimeoutError("private"), URLError(TimeoutError("private"))):
            with self.subTest(error=type(error).__name__):
                send.reset_mock()
                send.side_effect = error
                with self.assertRaises(ContractError) as failure:
                    analyze(SAMPLE, "folder", "dummy-key")
                self.assertEqual(str(failure.exception), "network_error_TimeoutError")
                send.assert_called_once()

    def test_skip_before_network(self, send):
        for delta in [{"status": "processing"}, {"analysis": None}, {"model": "other"},
                      {"page_count": 1}, {"_id": False}]:
            with self.subTest(delta=delta), self.assertRaises(ContractError):
                analyze(SAMPLE | delta, "folder", "dummy-key")
        send.assert_not_called()

    def test_reject_bad_answers(self, send):
        gap = sample_reply()
        gap["documents"][0]["to"] = 1
        for reply, code in [
            (response(gap), "invalid_range"),
            (response(sample_reply(), "ALTERNATIVE_STATUS_TRUNCATED_FINAL"), "incomplete_completion"),
            (io.BytesIO(b"no json"), "invalid_api_response"),
            (io.BytesIO(b'{"result":{}}'), "invalid_completion"),
        ]:
            send.return_value = reply
            with self.subTest(code=code), self.assertRaisesRegex(ContractError, code):
                analyze(SAMPLE, "folder", "dummy-key")

    def test_semantic_errors_despite_valid_schema(self, send):
        answer = sample_reply()
        answer["documents"][1]["document_date"] = "2026-12-14"
        send.return_value = response(answer)
        result, _ = analyze(SAMPLE, "folder", "dummy-key")
        self.assertEqual(check_sample(result), ["дата акта должна быть пустой"])

    def test_bad_paste_prompts_again_locally(self, send):
        send.return_value = response(sample_reply())
        with (patch("sys.argv", ["pilot.py", "--folder-id", "folder"]),
              patch("sys.stdin.isatty", return_value=True),
              patch("getpass.getpass", side_effect=["\x16", "лишнее dummy-key", "Api-Key dummy-key"]) as ask,
              patch("sys.stdout", new_callable=io.StringIO) as out):
            self.assertEqual(main(), 0)
            self.assertEqual(ask.call_count, 3)
            send.assert_called_once()
            self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Api-Key dummy-key")
            self.assertNotIn("dummy-key", out.getvalue())

    def test_interactive_cancel_error_and_success(self, send):
        with (patch("sys.argv", ["pilot.py", "--folder-id", "folder"]),
              patch("sys.stdin.isatty", return_value=True),
              patch("getpass.getpass", side_effect=["", "dummy-key", "dummy-key"]),
              patch("sys.stdout", new_callable=io.StringIO) as out):
            self.assertEqual(main(), 0)
            send.assert_not_called()
            send.side_effect = HTTPError(ENDPOINT, 403, "dummy-key", {}, None)
            self.assertEqual(main(), 1)
            self.assertIn("http_403", out.getvalue())
            send.assert_called_once()
            send.side_effect = None
            send.return_value = response(sample_reply())
            self.assertEqual(main(), 0)
            self.assertIn("0.80", out.getvalue())
            self.assertNotIn("dummy-key", out.getvalue())
