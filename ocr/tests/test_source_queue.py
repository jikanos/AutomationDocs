"""Queue input, crash recovery and isolation from timer/backfill tests (offline)."""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mongomock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr
from source_queue import QUEUE_EVENT, TIMER_EVENT


ARN = "yrn:yc:ymq:ru-central1:test:automationdocs-ocr"


def envelope(body='{"source_id":42}', arn=ARN):
    return {"messages": [{
        "event_metadata": {"event_type": QUEUE_EVENT},
        "details": {"queue_id": arn, "message": {"body": body}},
    }]}


class QueueInput(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.results = self.db.ocr_results
        self.file = {"sha256": "a" * 64, "mime_type": "application/pdf", "size_bytes": 4}
        self.db.sources.insert_many([{"_id": i, "file": dict(self.file)} for i in [3, 42]])
        self.context = SimpleNamespace(token={"access_token": "fixture"})
        self.enterContext(patch.dict(os.environ, {
            "OCR_SOURCE_QUEUE_ARN": ARN,
            "OCR_ANALYZER_QUEUE_URL": "https://message-queue.api.cloud.yandex.net/cloud/id/document-analyzer",
            "OCR_YMQ_ACCESS_KEY_ID": "id", "OCR_YMQ_SECRET_ACCESS_KEY": "secret",
        }))
        self.connect = self.enterContext(patch.object(ocr, "storedoc_database"))
        self.connect.return_value.__enter__.return_value = self.db
        self.send = self.enterContext(patch.object(ocr, "send_event"))
        self.read = self.enterContext(patch.object(ocr, "read_original", return_value=b"fake"))
        self.enterContext(patch.object(ocr, "count_pages", return_value=1))
        self.enterContext(patch.object(ocr, "configured_credentials", return_value=("x", "y")))
        self.vision = self.enterContext(patch.object(ocr, "VisionOCR")).return_value.recognize
        self.vision.return_value = [{"fullText": "local"}]

    def test_strict_envelope_never_falls_through_to_scan_or_admin(self):
        for event in [
            {"messages": []}, {"messages": [None]}, {"messages": {}},
            {"messages": envelope()["messages"] * 2}, {"messages": [{"details": {}}]},
            {**envelope(), "source_id": 3}, {**envelope(), "mode": "backfill_analysis"},
            {"mode": "flush_pending", "source_id": 42}, {"unexpected": True},
            {"source_id": None}, envelope(arn=ARN + "-other"),
            *[envelope(body) for body in (
                "", "oops", None, {}, '[]', '[["source_id",42]]', 'null', 'true',
                '{"source_id":-1}', '{"source_id":true}', '{"source_id":"42"}',
                '{"source_id":0}', '{"source_id":9223372036854775808}',
                '{"source_id":42,"mode":"publish_analysis"}', '{"source_id":3,"source_id":42}',
                '{"source_id":42,"probe":"ocr-v1"}', '{"source_id":42}' + " " * 300,
            )],
        ]:
            with self.subTest(event=event), self.assertRaises(ValueError):
                ocr.handler(event, self.context)
        for arn in ("", "bad", ARN+"-dlq", "yrn:yc:ymq:ru-central1:test:document-analyzer"):
            with patch.dict(os.environ, {"OCR_SOURCE_QUEUE_ARN": arn}), self.assertRaises(ValueError):
                ocr.handler(envelope(arn=arn), self.context)
        self.connect.assert_not_called()
        self.vision.assert_not_called()
        self.send.assert_not_called()

    def test_timer_and_check_are_separate(self):
        check = ocr.handler({"mode": "check_queue"}, None)
        self.assertEqual(check["source_queue_name"], "automationdocs-ocr")
        self.assertTrue(check["queue_configured"])
        probe = ocr.handler(envelope('{"probe":"ocr-v1"}'), None)
        self.assertEqual(probe["result"], "ocr_queue_probe")
        self.assertTrue(probe["analyzer_configured"])
        self.connect.assert_not_called()
        self.send.assert_not_called()
        timer = {"messages": [{"event_metadata": {"event_type": TIMER_EVENT},
                                "details": {"trigger_id": "timer", "payload": ""}}]}
        with patch.object(ocr, "run", return_value={"failed": 0}) as run:
            ocr.handler(timer, self.context)
            self.assertIsNone(run.call_args.args[1])
            with self.assertRaises(ValueError):
                ocr.handler({"messages": [{"event_metadata": {"event_type": TIMER_EVENT},
                                                        "details": {"queue_id": ARN}}]}, self.context)
            run.assert_called_once()

    def test_exact_source_and_duplicate(self):
        response = ocr.handler(envelope(), self.context)
        self.assertEqual((response["source_id"], response["written"], response["queued"]), (42, 1, 1))
        self.assertIsNone(self.results.find_one({"_id": 3}))
        self.assertEqual(ocr.handler(envelope(), self.context)["skipped"], 1)
        self.read.assert_called_once()
        self.vision.assert_called_once()
        self.send.assert_called_once()

    def test_failed_publication_redelivers_original_event_without_vision(self):
        self.send.side_effect = [TimeoutError("private"), None]
        with self.assertRaisesRegex(RuntimeError, "queue_failed") as failure:
            ocr.handler(envelope(), self.context)
        self.assertNotIn("private", str(failure.exception))
        self.assertTrue(self.results.find_one()["analysis_event"]["pending"])
        retry = ocr.handler(envelope(), self.context)
        self.assertEqual((retry["skipped"], retry["queued"]), (1, 1))
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.vision.assert_called_once()

    def test_busy_owner_and_deferred_copy_must_not_ack(self):
        owner = ocr.claim_source(self.results, self.db.sources.find_one({"_id": 3}))
        for number in (3, 42):
            with self.assertRaises(RuntimeError):
                ocr.handler(envelope(json.dumps({"source_id": number})), self.context)
        self.assertEqual(self.results.find_one({"_id": 42})["status"], "deferred")
        self.vision.assert_not_called()
        self.results.update_one(owner, {"$set": {"until": datetime.now(timezone.utc) - timedelta(minutes=1)}})
        self.assertEqual(ocr.handler(envelope(), self.context)["written"], 1)
        self.vision.assert_called_once()

    def test_identical_sources_do_not_both_defer(self):
        later = self.db.sources.find_one({"_id": 42})
        owner = ocr.claim_source(self.results, later)
        def competing_worker(_):
            ocr.defer_source(self.results, owner, timedelta(minutes=1))
        with patch.object(ocr.time, "sleep", side_effect=competing_worker) as delay:
            self.assertEqual(ocr.handler(envelope('{"source_id":3}'), self.context)["written"], 1)
        delay.assert_called_once()
        self.assertEqual(ocr.handler(envelope(), self.context)["reused"], 1)
        self.vision.assert_called_once()

    def test_live_higher_id_never_ignored_after_wait(self):
        ocr.claim_source(self.results, self.db.sources.find_one({"_id": 42}))
        with patch.object(ocr.time, "sleep") as delay, self.assertRaises(RuntimeError):
            ocr.handler(envelope('{"source_id":3}'), self.context)
        self.assertEqual(delay.call_count, 3)
        self.vision.assert_not_called()

    def test_damaged_duplicate_missing_and_unsupported(self):
        self.results.insert_one({"_id": 42, "status": "damaged_duplicate", "source_sha256": "a"*64})
        self.assertEqual(ocr.handler(envelope(), self.context)["skipped"], 1)
        with self.assertRaises(RuntimeError):
            ocr.handler(envelope('{"source_id":99}'), self.context)
        self.db.sources.update_one({"_id": 3}, {"$set": {"file.size_bytes": ocr.MAX_FILE_SIZE+1}})
        with self.assertRaises(RuntimeError):
            ocr.handler(envelope('{"source_id":3}'), self.context)
        self.read.assert_not_called()
        self.vision.assert_not_called()
        self.send.assert_not_called()

    def test_missing_output_settings_do_not_strand_ocr(self):
        with patch.dict(os.environ, {"OCR_ANALYZER_QUEUE_URL": ""}):
            with self.assertRaisesRegex(RuntimeError, "analyzer_queue_not_configured"):
                ocr.handler(envelope(), self.context)
        self.connect.assert_not_called()
        self.vision.assert_not_called()

    def test_flush_pending_without_ocr(self):
        for i in (3, 42):
            self.results.insert_one({"_id": i, "model": "page",
                                     "analysis_event": {"pending": i == 42, "id": "a"*24}})
        self.assertEqual(ocr.handler({"mode": "flush_pending"}, None)["queued"], 1)
        self.assertEqual(ocr.handler({"mode": "flush_pending"}, None)["queued"], 0)
        self.send.assert_called_once_with(42, "a"*24)
        self.read.assert_not_called()
        self.vision.assert_not_called()
