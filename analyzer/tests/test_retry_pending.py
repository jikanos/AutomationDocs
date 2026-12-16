"""Offline checks for manual recovery of old, published analysis events."""

import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import document_analyzer as worker
from pilot import SAMPLE
from test_ai_studio import response, sample_reply


def event_id(age_minutes):
    stamp = datetime.now(timezone.utc) - timedelta(minutes=age_minutes)
    return f"{int(stamp.timestamp()):08x}" + "a" * 16


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.rows = self.db.ocr_results
        self.ocr = deepcopy(SAMPLE) | {
            "recognized_at": datetime.now(timezone.utc) - timedelta(days=2),
            "source_sha256": "a" * 64, "analysis_event": {"id": event_id(120)},
        }
        self.rows.find_one.return_value = self.ocr
        self.rows.update_one.return_value.matched_count = 1
        self.db.sources.find_one.return_value = {"_id": 1}
        self.client = self.enterContext(patch.object(worker, "_connect"))
        self.client.return_value.__enter__.return_value.__getitem__.return_value = self.db
        self.enterContext(patch.dict(os.environ, {"ANALYZER_STOREDOC_DATABASE": "example",
                                                "ANALYZER_QUEUE_ARN": "test-queue"}))
        self.enterContext(patch.object(worker, "_bson_size", return_value=1000))
        self.request = self.enterContext(patch("analyzer_core.ai_studio.urlopen"))
        self.request.return_value = response(sample_reply())
        self.ctx = SimpleNamespace(token={"access_token": "private-token"}, function_folder_id="folder")
        self.batch = {"mode": "retry_pending", "dry_run": False, "retry_id": "batch-1", "source_ids": [1]}

    def assert_no_changes(self):
        self.request.assert_not_called()
        self.rows.find_one_and_update.assert_not_called()
        self.rows.update_one.assert_not_called()

    def mock_preview(self, count):
        self.rows.aggregate.return_value = [
            {"_id": i, "recognized_at": self.ocr["recognized_at"], "source_sha256": "a" * 64,
             "analysis_event": self.ocr["analysis_event"], "page_count": 3, "actual": 3}
            for i in range(1, count+1)]
        self.db.sources.find.return_value = [
            {"_id": i, "file": {"sha256": "a" * 64}} for i in range(1, count+1)]
        self.rows.find.return_value = [{"_id": i} for i in range(1, count+1)]

    def test_default_and_explicit_preview_are_read_only(self):
        self.mock_preview(1)
        for event in ({"mode": "retry_pending"},
                      {"mode": "retry_pending", "source_ids": [1], "dry_run": True},
                      self.batch | {"dry_run": True}):
            plan = worker.handler(event, None)
            self.assertTrue(plan["dry_run"])
            self.assertEqual((plan["eligible"], plan["eligible_pages"], plan["source_ids"]), (1, 3, [1]))
            self.assertFalse(plan["skipped"])
        self.rows.find_one.assert_not_called()
        self.assert_no_changes()

    def test_preview_filters_stale_hash_missing_event_and_unreadable_pages(self):
        self.mock_preview(5)
        self.rows.find.return_value.pop(1)
        self.db.sources.find.return_value[2]["file"] = {}
        self.rows.aggregate.return_value[3]["analysis_event"] = {"id": event_id(10)}
        self.rows.aggregate.return_value[4]["actual"] = 2
        plan = worker.handler({"mode": "retry_pending", "source_ids": [1, 2, 3, 4, 5, 6]}, None)
        self.assertEqual(plan["source_ids"], [1])
        self.assertEqual(plan["skipped"], {"2": "no_readable_text", "3": "source_mismatch",
                                          "4": "recent_event", "5": "incomplete_ocr", "6": "not_pending"})
        self.assertEqual(self.rows.aggregate.call_args.args[0][0]["$match"]["_id"]["$in"], [1, 2, 3, 4, 5, 6])
        self.assert_no_changes()

    def test_preview_counts_only_eligible_records_toward_limit(self):
        self.mock_preview(52)
        self.rows.find.return_value.pop(0)
        plan = worker.handler({"mode": "retry_pending"}, None)
        self.assertTrue(plan["truncated"])
        self.assertEqual(plan["source_ids"], list(range(2, 52)))
        self.assertEqual(plan["eligible_pages"], 150)
        self.assertIn("1", plan["skipped"])
        self.assert_no_changes()

    def test_reject_ambiguous_paid_requests_and_queue_injection(self):
        queue = {"messages": [{
            "event_metadata": {"event_type": worker.YMQ_EVENT},
            "details": {"queue_id": "test-queue", "message": {"body": json.dumps(self.batch)}},
        }]}
        for event in (queue, self.batch | queue, {"mode": "retry_pending", "dry_run": False},
                      {"mode": "retry_pending", "dry_run": False, "source_ids": [1]},
                      self.batch | {"retry_id": ""}, self.batch | {"dry_run": 0},
                      self.batch | {"source_id": 1}, self.batch | {"source_ids": []},
                      self.batch | {"source_ids": [1, 1]}, self.batch | {"source_ids": [True]},
                      self.batch | {"source_ids": list(range(1, 52))}):
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        self.client.assert_not_called()
        self.assert_no_changes()

    def test_exclude_fresh_busy_unsent_unreadable_or_existing_results(self):
        for delta in ({"analysis_event": {"id": event_id(30)}},
                      {"analysis_event": {"id": "invalid"}},
                      {"analysis_event": {"id": event_id(120), "pending": True}},
                      {"analysis": {"status": "completed", "documents": [{}]}},
                      {"analysis": {"status": "failed", "documents": []}},
                      {"analysis_claim": {"until": datetime.now(timezone.utc) + timedelta(minutes=1)}},
                      {"analysis_error": "timeout"}, {"analysis_retry_id": "batch-1"},
                      {"pages": [{"fullText": "  "}] * 3}, {"status": "processing"}):
            with self.subTest(delta=delta):
                self.rows.find_one.return_value = self.ocr | delta
                self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.rows.find_one.return_value = {k: v for k, v in self.ocr.items() if k != "analysis_event"}
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.rows.find_one.return_value = self.ocr
        self.db.sources.find_one.return_value = None
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.assert_no_changes()

    def test_success_guards_event_and_owner_then_clears_state(self):
        result = worker.handler(self.batch, self.ctx)
        self.assertFalse(result["dry_run"])
        self.assertEqual((result["completed"], result["documents"], result["written_ids"]), (1, 2, [1]))
        self.request.assert_called_once()
        acquire, mark = self.rows.find_one_and_update.call_args.args
        save, change = self.rows.update_one.call_args.args
        for match in (acquire, save):
            self.assertIn(self.ocr["analysis_event"]["id"], str(match))
            self.assertEqual(match["analysis"], {"$exists": False})
        self.assertEqual(mark["$set"]["analysis_retry_id"], "batch-1")
        self.assertEqual(save["analysis_claim.id"], mark["$set"]["analysis_claim"]["id"])
        self.assertEqual(change["$set"]["analysis"]["status"], "completed")
        self.assertTrue({"analysis_claim", "analysis_event", "analysis_retry_id"} <= set(change["$unset"]))

    def test_concurrent_claim_and_event_replacement(self):
        self.rows.find_one_and_update.return_value = None
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.request.assert_not_called()
        self.rows.find_one_and_update.return_value = {"_id": 1}
        self.rows.update_one.return_value.matched_count = 0
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.request.assert_called_once()
        self.assertEqual(self.rows.update_one.call_args.args[1], {"$unset": {"analysis_claim": ""}})

    def test_failed_answer_is_saved_but_not_counted_as_completed(self):
        self.request.return_value = response(None, "length", raw="partial")
        result = worker.handler(self.batch, self.ctx)
        saved = self.rows.update_one.call_args.args[1]["$set"]["analysis"]
        self.assertEqual((saved["status"], saved["raw_response"]), ("failed", "partial"))
        self.assertEqual(result["completed"], 0)
        self.assertIn("1", result["failed"])
        self.assertNotIn("partial", str(result))

    def test_timeout_keeps_attempt_marker_and_stops_batch(self):
        self.request.side_effect = TimeoutError("private")
        result = worker.handler(self.batch | {"source_ids": [1, 2]}, self.ctx)
        self.assertEqual(result["remaining"], [2])
        self.assertIn("1", result["failed"])
        self.assertIsNone(result["tokens"])
        self.assertNotIn("private", str(result))
        cleanup = self.rows.update_one.call_args.args[1]
        self.assertEqual(cleanup["$unset"], {"analysis_claim": ""})
        self.ocr["analysis_retry_id"] = "batch-1"
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.request.assert_called_once()

    def test_time_budget_returns_unstarted_sources(self):
        with patch.object(worker, "time") as clock:
            clock.monotonic.side_effect = [0, 0, worker.RETRY_START_WINDOW]
            result = worker.handler(self.batch | {"source_ids": [1, 2, 3]}, self.ctx)
        self.assertEqual(result["remaining"], [2, 3])
        self.assertEqual(result["written_ids"], [1])
        self.request.assert_called_once()
