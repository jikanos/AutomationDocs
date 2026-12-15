"""Offline function tests. All records and LLM responses are synthetic."""

import io
import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import document_analyzer as worker
from analyzer_core.contract import ContractError
from pilot import SAMPLE
from test_ai_studio import response, sample_reply


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.ocr = deepcopy(SAMPLE) | {"source_sha256": "a" * 64, "recognized_at": datetime.now(timezone.utc)}
        self.db.ocr_results.find_one.return_value = self.ocr
        self.db.sources.find_one.return_value = {"_id": 1}
        self.update = self.db.ocr_results.update_one
        self.update.return_value.matched_count = 1
        self.ctx = SimpleNamespace(token={"access_token": "private-token"}, function_folder_id="folder")
        self.request = self.enterContext(patch("analyzer_core.ai_studio.urlopen"))
        self.request.return_value = response(sample_reply())
        self.size = self.enterContext(patch.object(worker, "_bson_size", return_value=worker.BSON_LIMIT))
        self.client = self.enterContext(patch.object(worker, "_connect"))
        self.client.return_value.__enter__.return_value.__getitem__.return_value = self.db
        self.enterContext(patch.dict(os.environ, {"ANALYZER_STOREDOC_DATABASE": "example"}))

    def test_strict_single_source(self):
        for event in (None, {}, [], {"messages": []}, {"source_id": True}, {"source_id": "1"},
                      {"source_id": 0}, {"source_id": 2**63}, {"source_id": 1, "mode": "batch"},
                      {"source_id": 1, "api_key": "private"}):
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        self.client.assert_not_called()
        self.request.assert_not_called()

    def test_check_default_is_free_and_read_only(self):
        summary = worker.handler({"source_id": 1}, None)
        self.assertEqual(summary["result"], "ready")
        self.assertEqual(summary["pages"], 3)
        self.db.sources.find_one.assert_called_once_with({"_id": 1, "file.sha256": "a"*64}, {"_id": 1})
        self.request.assert_not_called()
        self.update.assert_not_called()

    def test_write_only_analysis_and_avoid_paying_twice(self):
        event = {"source_id": 1, "mode": "write"}
        before = deepcopy(self.ocr)
        summary = worker.handler(event, self.ctx)
        self.assertEqual(summary, {"source_id": 1, "result": "written", "written": 1,
                                   "tokens": 1000, "documents": 2, "analysis_status": "completed",
                                   "reasoning_tokens": 0})
        request = self.request.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer private-token")
        self.assertNotIn(b"private-token", request.data)
        self.assertEqual(json.loads(request.data)["model"], "gpt://folder/deepseek-v4.1-flash")
        self.assertEqual(json.loads(request.data)["reasoning_effort"], "none")
        self.assertEqual(request.get_header("Openai-project"), "folder")
        self.assertEqual(self.ocr, before)
        self.update.assert_called_once()
        predicate, change = self.update.call_args.args
        self.db.ocr_results.find_one_and_update.assert_called_once()
        claim = self.db.ocr_results.find_one_and_update.call_args.args[1]["$set"]["analysis_claim"]
        self.assertEqual(predicate, {"_id": 1, "analysis_claim.id": claim["id"],
                                     "source_sha256": "a"*64, "model": "page",
                                     "recognized_at": before["recognized_at"], "page_count": 3,
                                     "status": {"$exists": False}, "analysis": {"$exists": False},
                                     "pages": {"$size": 3}})
        self.assertEqual(self.update.call_args.kwargs, {"upsert": False})
        self.assertEqual(set(change), {"$set", "$unset"})
        self.assertEqual(set(change["$unset"]), {"analysis_claim", "analysis_event", "analysis_error"})
        self.assertEqual(list(change["$set"]), ["analysis"])
        analysis = change["$set"]["analysis"]
        self.assertEqual(analysis["documents"][1]["category"], "transactions")
        self.assertEqual(json.loads(analysis["raw_response"]), sample_reply())
        self.assertEqual(analysis["completion_status"], "stop")
        self.assertEqual(analysis["status"], "completed")
        self.assertEqual(analysis["model"], "deepseek-v4.1-flash")
        self.assertNotIn("review_items", analysis)
        self.size.assert_called_once_with(before | {"analysis": analysis})
        self.db.ocr_results.find_one.return_value = before | change["$set"]
        self.assertEqual(worker.handler(event, self.ctx)["result"], "already_analyzed")
        self.request.assert_called_once()
        self.update.assert_called_once()

    def test_skip_before_payment(self):
        for record in [None, self.ocr | {"model": "table"}, self.ocr | {"analysis": None},
                       *(self.ocr | {"status": s} for s in ("processing", "damaged_duplicate", "deferred"))]:
            self.db.ocr_results.find_one.return_value = record
            self.assertEqual(worker.run_one(self.db, 1, "write", self.ctx)["written"], 0)
        self.db.ocr_results.find_one.return_value = self.ocr
        self.db.sources.find_one.return_value = None
        self.assertEqual(worker.run_one(self.db, 1, "write", self.ctx)["result"], "source_mismatch")
        self.request.assert_not_called()
        self.update.assert_not_called()

    def test_incomplete_ocr_or_missing_context(self):
        for delta in ({"recognized_at": None}, {"source_sha256": "x"*64},
                      {"page_count": 4}, {"pages": [{}]*3}):
            self.db.ocr_results.find_one.return_value = self.ocr | delta
            with self.assertRaises(ContractError):
                worker.run_one(self.db, 1, "write", self.ctx)
        self.db.ocr_results.find_one.return_value = self.ocr
        with self.assertRaisesRegex(ContractError, "missing_function_identity"):
            worker.run_one(self.db, 1, "write", None)
        self.request.assert_not_called()
        self.update.assert_not_called()

    def test_lost_race_does_not_repeat(self):
        self.update.return_value.matched_count = 0
        result = worker.run_one(self.db, 1, "write", self.ctx)
        self.assertEqual(result["result"], "snapshot_changed")
        self.assertEqual(result["written"], 0)
        self.assertEqual(self.update.call_count, 2)
        self.assertEqual(self.update.call_args.args[1], {"$unset": {"analysis_claim": ""}})
        self.request.assert_called_once()

    def test_source_changed_during_analysis(self):
        self.db.sources.find_one.side_effect = [{"_id": 1}, None]
        result = worker.run_one(self.db, 1, "write", self.ctx)
        self.assertEqual(result["result"], "source_changed")
        self.update.assert_called_once()
        self.assertEqual(self.update.call_args.args[1], {"$unset": {"analysis_claim": ""}})

    def test_oversize_analysis_never_written(self):
        self.size.return_value = worker.BSON_LIMIT + 1
        with self.assertRaisesRegex(ContractError, "analysis_too_large"):
            worker.run_one(self.db, 1, "write", self.ctx)
        self.update.assert_called_once()
        predicate, cleanup = self.update.call_args.args
        self.assertEqual(cleanup, {"$unset": {"analysis_claim": ""},
                                   "$set": {"analysis_error": "analysis_too_large"}})
        self.assertIn("analysis_claim.id", predicate)

    def test_private_details_not_in_errors(self):
        self.db.ocr_results.find_one.side_effect = ValueError("private data")
        with self.assertRaises(RuntimeError) as failure:
            worker.handler({"source_id": 1, "mode": "write"}, self.ctx)
        self.assertNotIn("private", str(failure.exception))
        self.assertTrue(failure.exception.__suppress_context__)
        self.request.assert_not_called()

    def queue_event(self, source_id=1094, event_id="e"*24):
        self.enterContext(patch.dict(os.environ, {"ANALYZER_QUEUE_ARN": "yrn:yc:ymq:ru-central1:test:queue"}))
        return {"messages": [{
            "event_metadata": {"event_type": "yandex.cloud.events.messagequeue.QueueMessage"},
            "details": {
                "queue_id": "yrn:yc:ymq:ru-central1:test:queue",
                "message": {"body": json.dumps({"source_id": source_id, "event_id": event_id})},
            },
        }]}

    def test_reject_malformed_or_untrusted_messages_before_connecting(self):
        for event in (self.queue_event(True), self.queue_event(event_id="bad"), {"messages": []},
                      {"messages": self.queue_event()["messages"]*2}, {"messages": [{}]}):
            with self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        for body in ("not json", "[]", "{}", '{"source_id":1094,"mode":"write"}', {"source_id": 1094}):
            event = self.queue_event()
            event["messages"][0]["details"]["message"]["body"] = body
            with self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        for queue in ("", "yrn:yc:ymq:ru-central1:other:queue"):
            event = self.queue_event()
            with patch.dict(os.environ, {"ANALYZER_QUEUE_ARN": queue}), self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        event = self.queue_event()
        event["messages"][0]["event_metadata"]["event_type"] = "timer"
        with self.assertRaises(RuntimeError):
            worker.handler(event, self.ctx)
        self.client.assert_not_called()
        self.request.assert_not_called()

    def test_queue_accepts_matching_event_for_first_source(self):
        self.ocr.update(_id=1, analysis_event={"id": "e"*24})
        with patch("builtins.print"):
            result = worker.handler(self.queue_event(1), self.ctx)
        self.assertEqual(result["result"], "written")
        self.assertEqual(self.update.call_args.args[0]["_id"], 1)
        self.request.assert_called_once()

    def test_skip_stale_and_duplicate_events_without_spending(self):
        with patch("builtins.print"):
            self.ocr.update(_id=1)
            self.assertEqual(worker.handler(self.queue_event(1), self.ctx)["result"], "obsolete_event")
            self.ocr.update(_id=1094, analysis_event={"id": "a"*24})
            self.assertEqual(worker.handler(self.queue_event(), self.ctx)["result"], "obsolete_event")
            self.ocr["analysis"] = {}
            self.assertEqual(worker.handler(self.queue_event(), self.ctx)["result"], "already_analyzed")
        self.db.ocr_results.find_one_and_update.assert_not_called()
        self.request.assert_not_called()

    def test_queue_writes_one_matching_record_and_logs_no_content(self):
        self.ocr.update(_id=1094, analysis_event={"id":"e"*24, "pending": True})
        with patch("builtins.print") as log:
            result = worker.handler(self.queue_event(), self.ctx)
        self.assertEqual(result["written"], 1)
        self.assertEqual(json.loads(log.call_args.args[0]), result)
        self.request.assert_called_once()
        claim_filter, change = self.db.ocr_results.find_one_and_update.call_args.args
        self.assertEqual(claim_filter["analysis_event.id"], "e"*24)
        self.assertEqual(claim_filter["analysis"], {"$exists": False})
        self.assertIn("analysis_claim.until", claim_filter["$or"][1])
        write_filter = self.update.call_args.args[0]
        self.assertEqual(write_filter["analysis_claim.id"], change["$set"]["analysis_claim"]["id"])
        self.assertEqual(write_filter["analysis_event.id"], "e"*24)
        self.assertNotIn("analysis_event", self.size.call_args.args[0])

    def test_queue_records_contradictions_once_even_after_redelivery(self):
        self.ocr["analysis_event"] = {"id": "e"*24}
        event = self.queue_event(1)
        answer = sample_reply()
        answer["documents"][0]["to"] = 1  # Page 2 is missing.
        answer["documents"][1]["table_pages"] = []  # Mixed but no tables listed.
        answer["documents"][1]["title"] = "private-title"
        self.request.return_value = response(answer)

        with patch("builtins.print") as log:
            result = worker.handler(event, self.ctx)
            self.assertEqual(result["result"], "written")
            self.assertEqual(result["written"], 1)
            self.assertEqual(result["tokens"], 1000)
            change = self.update.call_args.args[1]
            self.assertEqual(set(change["$unset"]), {"analysis_claim", "analysis_event", "analysis_error"})
            analysis = change["$set"]["analysis"]
            self.assertEqual(json.loads(analysis["raw_response"]), answer)
            self.assertEqual(result["documents"], 2)
            self.assertEqual([(d["from"], d["to"]) for d in analysis["documents"]], [(1, 1), (3, 3)])
            self.assertEqual(analysis["documents"][1]["table_pages"], [])
            self.assertEqual(analysis["documents"][1]["content_type"], "mixed")
            self.assertNotIn("review_items", analysis)
            self.assertNotIn("review_items", result)
            self.assertNotIn("review_codes", result)

            saved = dict(self.ocr, analysis=analysis)
            del saved["analysis_event"]
            self.db.ocr_results.find_one.return_value = saved
            self.assertEqual(worker.handler(event, self.ctx)["result"], "already_analyzed")
        self.assertNotIn("private-title", str(log.call_args_list))
        self.assertNotIn("raw_response", str(log.call_args_list))
        self.request.assert_called_once()
        self.update.assert_called_once()

    def test_queue_keeps_unusable_model_text_exactly(self):
        self.ocr["analysis_event"] = {"id": "e"*24}
        event = self.queue_event(1)
        final = "stop"
        for text, status in (
            (' \n{"documents": [{"title":"private', "length"),
            (" \nprivate invalid JSON \t", final),
            ('{ "untrusted" : "private" }\n', final),
        ):
            with self.subTest(text=text), patch("builtins.print") as log:
                payload = json.loads(response({}, status).getvalue())
                payload["choices"][0]["message"]["content"] = text
                self.request.return_value = io.BytesIO(json.dumps(payload).encode())
                self.request.reset_mock()
                self.update.reset_mock()
                result = worker.handler(event, self.ctx)
                self.assertEqual(result["result"], "written")
                self.assertEqual(result["written"], 1)
                self.request.assert_called_once()
                self.update.assert_called_once()
                analysis = self.update.call_args.args[1]["$set"]["analysis"]
                self.assertEqual(analysis["raw_response"], text)
                self.assertEqual(analysis["completion_status"], status)
                self.assertEqual(analysis["documents"], [])
                self.assertEqual(result["documents"], 0)
                self.assertEqual(result["analysis_status"], "failed")
                self.assertEqual(analysis["status"], "failed")
                self.assertNotIn("review_items", analysis)
                self.assertNotIn("review_items", result)
                self.assertNotIn("review_codes", result)
                self.assertNotIn("private", str(log.call_args_list))
                self.assertNotIn("private", json.dumps(result))

    def test_failed_analysis_write_does_not_acknowledge_queue(self):
        self.ocr["analysis_event"] = {"id": "e"*24}
        answer = sample_reply()
        answer["documents"][1]["table_pages"] = []
        self.request.return_value = response(answer)
        self.update.side_effect = [TimeoutError("private database data"), MagicMock()]
        with patch("builtins.print") as log, self.assertRaises(RuntimeError) as failure:
            worker.handler(self.queue_event(1), self.ctx)
        self.assertNotIn("private", str(failure.exception))
        self.assertNotIn("private", str(log.call_args_list))
        self.request.assert_called_once()
        write, release = self.update.call_args_list
        self.assertIn("raw_response", write.args[1]["$set"]["analysis"])
        self.assertEqual(release.args[0]["analysis_claim.id"], write.args[0]["analysis_claim.id"])
        self.assertEqual(release.args[1], {"$unset": {"analysis_claim": ""},
                                           "$set": {"analysis_error": "analysis_exception"}})

    def test_busy_or_unready_message_is_not_acknowledged(self):
        self.ocr.update(_id=1094, analysis_event={"id":"e"*24})
        self.db.ocr_results.find_one_and_update.return_value = None
        with self.assertRaisesRegex(RuntimeError, "busy_or_changed"):
            worker.handler(self.queue_event(), self.ctx)
        self.assertEqual(worker.handler({"source_id": 1094, "mode":"write"}, self.ctx)["result"],
                         "busy_or_changed")
        self.db.ocr_results.find_one.return_value = None
        with self.assertRaisesRegex(RuntimeError, "ocr_not_ready"):
            worker.handler(self.queue_event(), self.ctx)
        self.request.assert_not_called()
        self.update.assert_not_called()

    def test_model_timeout_releases_own_claim_and_fails_trigger(self):
        self.ocr.update(_id=1094, analysis_event={"id":"e"*24})
        self.request.side_effect = TimeoutError("private")
        with self.assertRaisesRegex(RuntimeError, "network_error_TimeoutError"):
            worker.handler(self.queue_event(), self.ctx)
        self.request.assert_called_once()
        self.update.assert_called_once()
        owner = self.db.ocr_results.find_one_and_update.call_args.args[1]["$set"]["analysis_claim"]
        self.assertEqual(self.update.call_args.args[0], {"_id":1094, "analysis_claim.id":owner["id"]})
        self.assertEqual(self.update.call_args.args[1], {
            "$unset": {"analysis_claim": ""}, "$set": {"analysis_error": "network_error_TimeoutError"}})

    def test_check_distinguishes_saved_failure_from_pending_and_legacy_success(self):
        now = datetime.now(timezone.utc)
        for extra, expected in [
            ({}, "pending"),
            ({"analysis_event": {"id": "e"*24}}, "pending"),
            ({"analysis_claim": {"until": now + timedelta(minutes=3)}}, "processing"),
            ({"analysis_claim": {"until": (now + timedelta(minutes=2)).replace(tzinfo=None)},
              "analysis_error": "http_503"}, "processing"),
            ({"analysis_claim": {"until": now - timedelta(minutes=1)}}, "failed"),
            ({"analysis_error": "network_error_TimeoutError"}, "failed"),
            ({"analysis": {"completion_status": "ALTERNATIVE_STATUS_CONTENT_FILTER",
                           "documents": [], "raw_response": "private"}}, "failed"),
            ({"analysis": {"completion_status": "ALTERNATIVE_STATUS_FINAL",
                           "documents": [{"from": 1, "to": 3}]}}, "completed"),
            ({"analysis": {"completion_status": "length",
                           "documents": [{"from": 1, "to": 1}]}}, "failed"),
            ({"analysis": {"status": "failed", "documents": []}}, "failed"),
            ({"analysis": None}, "failed"),
        ]:
            with self.subTest(extra=extra):
                self.db.ocr_results.find_one.return_value = self.ocr | extra
                summary = worker.handler({"source_id": 1}, None)
                self.assertEqual(summary["analysis_status"], expected)
                self.assertNotIn("private", str(summary))
        self.request.assert_not_called()
        self.update.assert_not_called()
        self.db.ocr_results.find_one_and_update.assert_not_called()

    def test_saved_refusal_is_not_billed_again(self):
        self.ocr["analysis_event"] = {"id": "e"*24}
        event = self.queue_event(1)
        self.request.return_value = response({}, "content_filter", raw="private refusal")
        with patch("builtins.print") as log:
            first = worker.handler(event, self.ctx)
            self.assertEqual(first["analysis_status"], "failed")
            self.assertEqual(first["written"], 1)
            saved = self.update.call_args.args[1]["$set"]["analysis"]
            self.assertEqual(saved["raw_response"], "private refusal")
            self.assertEqual(saved["completion_status"], "content_filter")
            self.db.ocr_results.find_one.return_value = self.ocr | {"analysis": saved}
            again = worker.handler(event, self.ctx)
            self.assertEqual(again["result"], "already_analyzed")
            self.assertEqual(again["analysis_status"], "failed")
            self.assertNotIn("private refusal", str(log.call_args_list))
        self.request.assert_called_once()

    def _failed_answer(self, raw=None):
        if raw is None:
            raw = "```json\n" + json.dumps(sample_reply()) + "\n```"
        return {"raw_response": raw, "completion_status": "stop", "documents": [],
                "model": "deepseek-v4.1-flash", "status": "failed", "preserve": "extra"}

    def test_reparse_only_updates_derived_fields_and_is_idempotent(self):
        event = {"source_id": 1, "mode": "reparse"}
        saved = self._failed_answer()
        self.ocr["analysis"] = saved
        before = deepcopy(self.ocr)
        result = worker.handler(event, None)
        self.assertEqual(result, {"source_id": 1, "result": "reparsed", "analysis_status": "completed",
                                  "written": 1, "tokens": 0, "documents": 2})
        self.assertEqual(before, self.ocr)
        predicate, updates = self.update.call_args.args
        self.assertEqual(predicate, {
            "_id": 1, "model": "page", "source_sha256": "a"*64, "recognized_at": self.ocr["recognized_at"],
            "page_count": 3, "pages": {"$size": 3}, "status": {"$exists": False},
            "analysis": {"$eq": before["analysis"]}, "analysis_claim": {"$exists": False},
        })
        self.assertEqual(self.update.call_args.kwargs, {"upsert": False})
        self.assertEqual(set(updates), {"$set"})
        self.assertEqual(set(updates["$set"]), {"analysis.documents", "analysis.status"})
        self.assertEqual(updates["$set"]["analysis.status"], "completed")
        docs = updates["$set"]["analysis.documents"]
        self.assertEqual(docs[1]["category"], "transactions")
        self.assertTrue(docs[0]["filename"].endswith("2026-12-14.pdf"))
        self.ocr["analysis"] = saved | {"status": "completed", "documents": docs}
        self.size.assert_called_once_with(self.ocr)
        self.assertEqual(worker.handler(event, None)["result"], "already_analyzed")
        self.assertEqual(worker.handler({"source_id": 1, "mode": "write"}, self.ctx)["result"],
                         "already_analyzed")
        self.update.assert_called_once()
        self.request.assert_not_called()
        self.db.ocr_results.find_one_and_update.assert_not_called()

    def test_reparse_legacy_raw_json(self):
        self.ocr["analysis"] = {"raw_response": json.dumps(sample_reply()),
                                "completion_status": "ALTERNATIVE_STATUS_FINAL"}
        self.assertEqual(worker.handler({"source_id": 1, "mode": "reparse"}, None)["documents"], 2)
        self.request.assert_not_called()

    def test_reparse_skips_missing_unusable_or_protected_results(self):
        event = {"source_id": 1, "mode": "reparse"}
        saved = self._failed_answer()
        for fields, outcome in [
            ({}, "no_saved_response"),
            ({"analysis": None}, "no_saved_response"),
            ({"analysis": {}}, "no_saved_response"),
            ({"analysis": saved | {"documents": [{"from": 1}]}}, "already_analyzed"),
            ({"analysis": saved | {"status": "completed"}}, "already_analyzed"),
            ({"analysis": saved, "analysis_claim": {"id": "busy"}}, "busy_or_changed"),
            ({"analysis": saved, "status": "processing"}, "ocr_not_ready"),
            *[({"analysis": self._failed_answer(raw)}, "not_recoverable")
              for raw in ("", "refused", "```json\n{", '{"documents":[]}', '{"documents":[1]}')],
            *[({"analysis": saved | {"completion_status": reason}}, "not_recoverable")
              for reason in ("content_filter", "ALTERNATIVE_STATUS_CONTENT_FILTER", "length", None)],
        ]:
            with self.subTest(outcome=outcome):
                self.db.ocr_results.find_one.return_value = self.ocr | fields
                result = worker.handler(event, self.ctx)
                self.assertEqual(result["result"], outcome)
                self.assertEqual(result["written"], 0)
        self.request.assert_not_called()
        self.update.assert_not_called()
        self.db.ocr_results.find_one_and_update.assert_not_called()

    def test_reparse_guards_source_bson_size_and_concurrent_changes(self):
        event = {"source_id": 1, "mode": "reparse"}
        self.ocr["analysis"] = self._failed_answer()
        self.ocr["page_count"] = 2
        with self.assertRaisesRegex(RuntimeError, "page_count_mismatch"):
            worker.handler(event, None)
        self.ocr["page_count"] = 3
        self.size.return_value = worker.BSON_LIMIT + 1
        with self.assertRaisesRegex(RuntimeError, "analysis_too_large"):
            worker.handler(event, None)
        self.size.return_value = 10
        self.db.sources.find_one.side_effect = [None, {"_id": 1}, None, {"_id": 1}, {"_id": 1}]
        self.assertEqual(worker.handler(event, None)["result"], "source_mismatch")
        self.assertEqual(worker.handler(event, None)["result"], "source_changed")
        self.update.assert_not_called()
        self.update.return_value.matched_count = 0
        result = worker.handler(event, None)
        self.assertEqual(result["result"], "snapshot_changed")
        self.assertEqual(result["written"], 0)
        self.update.assert_called_once()
        self.request.assert_not_called()

    def test_queue_cannot_request_reparse(self):
        event = self.queue_event(1)
        event["messages"][0]["details"]["message"]["body"] = json.dumps(
            {"source_id": 1, "event_id": "e"*24, "mode": "reparse"})
        with self.assertRaisesRegex(RuntimeError, "invalid_message"):
            worker.handler(event, self.ctx)
        self.client.assert_not_called()
        self.request.assert_not_called()

    def _retry_event(self, *ids):
        return {"mode": "retry_failed", "retry_id": "archive_1", "source_ids": list(ids)}

    def test_retry_rejects_bad_batch_before_connecting(self):
        for event in (self._retry_event(), self._retry_event(1, 1), self._retry_event(2**63),
                      self._retry_event(1, False), self._retry_event(0), self._retry_event("1"),
                      self._retry_event(*range(1, 22)), self._retry_event(1) | {"retry_id": ""},
                      self._retry_event(1) | {"retry_id": "a/b"},
                      self._retry_event(1) | {"source_id": 1}, self._retry_event(1) | {"messages": []},
                      {"mode": "retry_failed", "source_ids": [1]}):
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        self.client.assert_not_called()
        self.request.assert_not_called()

    def test_retry_legacy_empty_results_only_after_success(self):
        for reason in ("ALTERNATIVE_STATUS_CONTENT_FILTER", "ALTERNATIVE_STATUS_TRUNCATED_FINAL"):
            self.request.reset_mock()
            self.request.return_value = response(sample_reply())
            self.update.reset_mock()
            saved = {"completion_status": reason, "raw_response": "private", "documents": []}
            self.ocr["analysis"] = saved
            before = deepcopy(self.ocr)
            result = worker.handler(self._retry_event(1), self.ctx)
            self.assertEqual(self.ocr, before)
            self.assertEqual(result["written_ids"], [1])
            self.assertEqual(result["tokens"], 1000)
            self.assertEqual(result["documents"], 2)
            self.assertEqual(result["remaining"], [])
            self.assertNotIn("private", str(result))
            self.request.assert_called_once()
            self.assertNotIn(b"private", self.request.call_args.args[0].data)
            reserve, mark = self.db.ocr_results.find_one_and_update.call_args.args
            self.assertEqual(reserve["analysis"], {"$eq": before["analysis"]})
            self.assertEqual(reserve["analysis_event"], {"$exists": False})
            self.assertEqual(reserve["analysis_retry_id"], {"$ne": "archive_1"})
            self.assertEqual(set(mark["$set"]), {"analysis_retry_id", "analysis_claim"})
            self.assertEqual(mark["$set"]["analysis_retry_id"], "archive_1")
            self.update.assert_called_once()
            condition, update = self.update.call_args.args
            self.assertEqual(condition["analysis"], {"$eq": before["analysis"]})
            self.assertEqual(condition["analysis_retry_id"], "archive_1")
            self.assertEqual(condition["analysis_claim.id"], mark["$set"]["analysis_claim"]["id"])
            self.assertEqual(update["$set"]["analysis"]["status"], "completed")
            self.assertIn("analysis_retry_id", update["$unset"])

    def test_retry_preserves_prior_reply_after_refusal_invalid_json_or_length(self):
        self.ocr["analysis"] = self._failed_answer("private")
        before = deepcopy(self.ocr)
        for reply in (response(None, "content_filter", raw="refused"), response(None, raw="{"),
                      response(sample_reply(), "length"), response({"documents": []})):
            self.update.reset_mock()
            self.request.return_value = reply
            result = worker.handler(self._retry_event(1), self.ctx)
            self.assertEqual(result["written"], 0)
            self.assertEqual(result["failed"], {"1": "previous_kept"})
            self.assertEqual(self.ocr, before)
            self.update.assert_called_once()
            self.assertEqual(self.update.call_args.args[1], {"$unset": {"analysis_claim": ""}})

    def test_retry_skips_success_missing_queued_and_same_batch(self):
        saved = self._failed_answer()
        for fields, reason in [
            ({}, "not_retryable"), ({"analysis": None}, "not_retryable"),
            ({"analysis": {"documents": []}}, "not_retryable"),
            ({"analysis": saved | {"status": "completed"}}, "not_retryable"),
            ({"analysis": saved | {"documents": [{"from": 1}]}}, "not_retryable"),
            ({"analysis": saved, "analysis_event": {"id": "stale"}}, "busy_or_changed"),
            ({"analysis": saved, "analysis_retry_id": "archive_1"}, "already_attempted"),
        ]:
            self.db.ocr_results.find_one.return_value = self.ocr | fields
            result = worker.handler(self._retry_event(1), self.ctx)
            self.assertEqual((result["skipped"] or result["failed"])["1"], reason)
        self.update.assert_not_called()
        self.request.assert_not_called()
        self.db.ocr_results.find_one_and_update.assert_not_called()

    def test_retry_stops_after_network_failure_and_releases_only_claim(self):
        self.ocr["analysis"] = self._failed_answer("private")
        self.request.side_effect = TimeoutError("private")
        result = worker.handler(self._retry_event(1, 2, 3), self.ctx)
        self.assertEqual(result["failed"], {"1": "network_error_TimeoutError"})
        self.assertEqual(result["remaining"], [2, 3])
        self.assertIsNone(result["tokens"])
        self.assertNotIn("private", str(result))
        self.request.assert_called_once()
        self.assertEqual(self.update.call_args.args[1], {"$unset": {"analysis_claim": ""}})

    def test_retry_rejects_races_and_never_charges_for_busy_record(self):
        self.ocr["analysis"] = self._failed_answer()
        self.db.ocr_results.find_one_and_update.return_value = None
        result = worker.handler(self._retry_event(1), self.ctx)
        self.assertEqual(result["failed"], {"1": "busy_or_changed"})
        self.request.assert_not_called()
        self.db.ocr_results.find_one_and_update.return_value = {"_id": 1}
        self.update.return_value.matched_count = 0
        result = worker.handler(self._retry_event(1), self.ctx)
        self.assertEqual(result["failed"], {"1": "snapshot_changed"})
        self.assertEqual(result["written"], 0)
        self.assertEqual(self.update.call_args.args[1], {"$unset": {"analysis_claim": ""}})

    def test_retry_time_limit_returns_unstarted_ids(self):
        self.ocr["analysis"] = self._failed_answer()
        with patch.object(worker, "time") as clock:
            clock.monotonic.side_effect = [0, 0, worker.RETRY_START_WINDOW]
            result = worker.handler(self._retry_event(1, 2, 3), self.ctx)
        self.assertEqual(result["remaining"], [2, 3])
        self.assertEqual(result["written_ids"], [1])
        self.request.assert_called_once()
