"""Offline function tests. All records and LLM responses are synthetic."""

import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timezone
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
                                   "tokens": 1000, "documents": 2, "review_items": 0})
        request = self.request.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer private-token")
        self.assertNotIn(b"private-token", request.data)
        self.assertEqual(json.loads(request.data)["modelUri"], "gpt://folder/yandexgpt-5.1")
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
        self.assertEqual(set(change["$unset"]), {"analysis_claim", "analysis_event"})
        self.assertEqual(list(change["$set"]), ["analysis"])
        analysis = change["$set"]["analysis"]
        self.assertEqual(analysis["documents"][1]["category"], "transactions")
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

    def test_oversize_and_invalid_analysis_never_written(self):
        self.size.return_value = worker.BSON_LIMIT + 1
        with self.assertRaisesRegex(ContractError, "analysis_too_large"):
            worker.run_one(self.db, 1, "write", self.ctx)
        self.request.return_value = response({"untrusted": "private"})
        with self.assertRaisesRegex(ContractError, "invalid_fields"):
            worker.run_one(self.db, 1, "write", self.ctx)
        self.assertEqual(self.update.call_count, 2)
        for args in self.update.call_args_list:
            self.assertEqual(args.args[1], {"$unset": {"analysis_claim": ""}})
            self.assertIn("analysis_claim.id", args.args[0])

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

    def test_skip_archive_stale_and_duplicate_events_without_spending(self):
        with patch("builtins.print"):
            self.assertEqual(worker.handler(self.queue_event(1093), self.ctx)["result"], "archive_ignored")
            self.db.ocr_results.find_one.assert_not_called()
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
        self.assertEqual(self.update.call_args.args[1], {"$unset":{"analysis_claim":""}})
