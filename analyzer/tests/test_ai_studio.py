import io
import json
import unittest
from copy import deepcopy
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from analyzer_core.ai_studio import ENDPOINT, MODEL, analyze, make_body
from analyzer_core.contract import ANALYSIS_SCHEMA, CATEGORIES, ContractError
from pilot import SAMPLE, check_sample, estimated_rubles, main


def sample_reply():
    return {
        "documents": [
            {"from": 1, "to": 2, "type": "contract", "title": "Договор оказания услуг № 17/26",
             "counterparty": "ООО Ромашка", "document_date": "2026-12-14",
             "content_type": "text", "table_pages": []},
            {"from": 3, "to": 3, "type": "act", "title": "Акт оказанных услуг",
             "counterparty": None, "document_date": None, "content_type": "mixed", "table_pages": [3]},
        ],
    }


def response(answer, status="stop", *, raw=None):
    result = {
        "choices": [{"finish_reason": status, "message": {
            "content": json.dumps(answer) if raw is None else raw, "reasoning_content": "private"}}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 100, "total_tokens": 1000,
                  "completion_tokens_details": {"reasoning_tokens": 0}},
    }
    return io.BytesIO(json.dumps(result).encode())


class CatalogTests(unittest.TestCase):
    def test_every_catalog_type_is_in_the_prompt_and_schema(self):
        body = make_body("test", [{"page": 1, "text": "Тест"}])
        instructions = body["messages"][0]["content"].splitlines()
        schema = body["response_format"]["json_schema"]["schema"]
        allowed = schema["properties"]["documents"]["items"]["properties"]["type"]["enum"]
        for category in CATEGORIES.values():
            for code, label in category["types"].items():
                with self.subTest(code=code):
                    self.assertIn(f"{code} — {label}", instructions)
                    self.assertEqual(allowed.count(code), 1)
        self.assertIn(None, allowed)
        self.assertIn("other", allowed)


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
        self.assertEqual(ENDPOINT, "https://ai.api.cloud.yandex.net/v1/chat/completions")
        self.assertEqual(headers["openai-project"], "folder")
        self.assertEqual(body["model"], "gpt://folder/deepseek-v4.1-flash")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertFalse(body["stream"])
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(body["response_format"]["json_schema"]["schema"], ANALYSIS_SCHEMA)
        self.assertNotIn("modelUri", body)
        self.assertNotIn("completionOptions", body)
        self.assertNotIn("review_items", json.dumps(body))
        self.assertNotIn("review_items", result)
        self.assertEqual(result["raw_response"], json.dumps(sample_reply()))
        self.assertEqual(result["completion_status"], "stop")
        self.assertEqual(result["model"], MODEL)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(usage["reasoningTokens"], 0)
        self.assertEqual(json.loads(body["messages"][1]["content"]),
                         [{"page": i, "text": p["fullText"]} for i, p in enumerate(SAMPLE["pages"], 1)])
        self.assertEqual(usage["totalTokens"], 1000)
        self.assertEqual(check_sample(result), [])
        self.assertEqual(result["documents"][1]["category"], "transactions")
        self.assertTrue(result["documents"][0]["filename"].endswith("S1-P1-2 — 2026-12-14.pdf"))

    def test_single_markdown_block_and_unmodified_raw_response(self, send):
        answer = sample_reply()
        answer["documents"][1]["title"] = "Акт с символами ```"
        data = json.dumps(answer, ensure_ascii=False)
        for raw in (data, "\ufeff  " + data, "```json\n" + data + "\n```",
                    "  \r\n``` JSON \r\n" + data + "\r\n```  ",
                    "```\n" + data + "\n```", "~~~json\n" + data + "\n~~~"):
            with self.subTest(prefix=raw[:12]):
                send.return_value = response(None, raw=raw)
                result, _ = analyze(SAMPLE, "folder", "dummy")
                self.assertEqual(result["status"], "completed")
                self.assertEqual(len(result["documents"]), 2)
                self.assertEqual(result["documents"][1]["title"], "Акт с символами ```")
                self.assertEqual(result["raw_response"], raw)

    def test_no_guessing_from_partial_or_ambiguous_markdown(self, send):
        data = json.dumps(sample_reply())
        block = "```json\n" + data + "\n```"
        for raw in (block[:-3], block + "\n" + block, "Answer:\n" + block,
                    block + "\nmore", block.replace("json", "python"),
                    block[:-3] + "~~~", "```json\n{bad}\n```"):
            with self.subTest(prefix=raw[:12]):
                send.return_value = response(None, raw=raw)
                result, _ = analyze(SAMPLE, "folder", "dummy")
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["documents"], [])
                self.assertEqual(result["raw_response"], raw)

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

    def test_truncated_text_and_unknown_usage_do_not_erase_the_reply(self, send):
        for raw in ('  {"documents": [ ', "", "not json", "[]", "null", '{"documents": []}'):
            with self.subTest(raw=raw):
                reply = {"choices": [{"message": {"content": raw}, "finish_reason": "length"}]}
                send.return_value = io.BytesIO(json.dumps(reply).encode())
                result, usage = analyze(SAMPLE, "folder", "dummy-key")
                self.assertEqual(result, {"raw_response": raw, "completion_status": "length",
                                          "model": MODEL, "status": "failed", "documents": []})
                self.assertIsNone(usage["totalTokens"])

    def test_refusals_and_truncation_are_saved_without_reasoning(self, send):
        for reason, message, raw in (
            ("content_filter", {"content": None}, ""),
            ("stop", {"content": None, "refusal": "declined"}, "declined"),
            ("length", {"content": None, "reasoning_content": "secret"}, ""),
            ("stop", {"content": '{"documents":[]}'}, '{"documents":[]}'),
            ("stop", {"content": "not json"}, "not json"),
        ):
            with self.subTest(reason=reason):
                reply = {"choices": [{"message": message, "finish_reason": reason}]}
                send.return_value = io.BytesIO(json.dumps(reply).encode())
                result, _ = analyze(SAMPLE, "folder", "dummy-key")
                self.assertEqual(result["raw_response"], raw)
                self.assertEqual(result["completion_status"], reason)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["documents"], [])
                self.assertNotIn("secret", str(result))

    def test_partial_documents_are_preserved_but_marked_failed(self, send):
        send.return_value = response(sample_reply(), "length")
        result, _ = analyze(SAMPLE, "folder", "dummy-key")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(result["documents"]), 2)

    def test_usage_with_cached_prompt_and_without_total(self, send):
        reply = json.loads(response(sample_reply()).getvalue())
        reply["usage"] = {"prompt_tokens": 1000, "completion_tokens": 100,
                          "prompt_tokens_details": {"cached_tokens": 400}}
        send.return_value = io.BytesIO(json.dumps(reply).encode())
        _, usage = analyze(SAMPLE, "folder", "dummy-key")
        self.assertEqual(usage["totalTokens"], 1100)
        self.assertEqual(usage["cachedTokens"], 400)
        self.assertEqual(float(estimated_rubles(usage)), 0.26)
        self.assertIsNone(usage["reasoningTokens"])

    def test_response_budget(self, send):
        for count, limit in [(1, 1024), (2, 1536), (4, 2048), (8, 3072), (100, 8192)]:
            self.assertEqual(make_body("folder", [{}] * count)["max_tokens"], limit)
        send.assert_not_called()

    def test_no_message_is_still_a_failure(self, send):
        for reply, code in [
            (io.BytesIO(b"no json"), "invalid_api_response"),
            (io.BytesIO(b'{"result":{}}'), "invalid_completion"),
            (io.BytesIO(b'{"choices":[{"message":{"content":null},"finish_reason":"stop"}]}'), "invalid_completion"),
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
            self.assertIn("0.32", out.getvalue())
            self.assertNotIn("dummy-key", out.getvalue())
