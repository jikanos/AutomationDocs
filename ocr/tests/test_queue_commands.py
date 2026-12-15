"""Local-only queue checks and explicit publication of one saved OCR result."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import mongomock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr


class QueueCommands(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.results = self.db.ocr_results
        self.db.sources.insert_one({"_id": 1019, "file": {"sha256": "a" * 64}})
        self.results.insert_one({
            "_id": 1019, "source_sha256": "a" * 64, "model": "page",
            "recognized_at": datetime(2026, 12, 15, tzinfo=timezone.utc),
            "page_count": 1, "pages": [{"fullText": "local fixture"}],
        })
        self.enterContext(patch.dict(os.environ, {
            "OCR_ANALYZER_QUEUE_URL": "https://message-queue.api.cloud.yandex.net/cloud/id/document-analyzer",
            "OCR_YMQ_ACCESS_KEY_ID": "private-id", "OCR_YMQ_SECRET_ACCESS_KEY": "private-key",
        }))
        self.connect = self.enterContext(patch.object(ocr, "storedoc_database"))
        self.connect.return_value.__enter__.return_value = self.db
        self.send = self.enterContext(patch.object(ocr, "send_event"))
        for attr in ("run", "CloudStorage", "VisionOCR"):
            self.enterContext(patch.object(ocr, attr, side_effect=AssertionError(attr)))
        self.command = {"mode": "publish_analysis", "source_id": 1019}

    def test_check_is_offline_and_never_exposes_values(self):
        with patch("analysis_queue.HTTPSConnection") as http:
            check = ocr.handler({"mode": "check_queue", "source_id": 0}, None)
        self.assertEqual(check["build"], ocr.BUILD)
        self.assertIs(check["queue_configured"], True)
        self.assertEqual(check["queue_name"], "document-analyzer")
        self.assertNotIn("private-", json.dumps(check))
        self.assertNotIn("https:", json.dumps(check))
        http.assert_not_called()
        self.connect.assert_not_called()
        self.send.assert_not_called()

    def test_incomplete_configuration_does_not_create_jobs(self):
        for key in ("OCR_ANALYZER_QUEUE_URL", "OCR_YMQ_ACCESS_KEY_ID", "OCR_YMQ_SECRET_ACCESS_KEY"):
            with self.subTest(key=key), patch.dict(os.environ, {key: " "}):
                response = ocr.handler(self.command, None)
                self.assertEqual(response["missing"], [key])
                self.assertEqual(response["result"], "queue_not_configured")
                self.assertNotIn("private-", json.dumps(response))
        with patch.dict(os.environ, {"OCR_ANALYZER_QUEUE_URL": "yrn:yc:ymq:bad"}):
            self.assertFalse(ocr.handler(self.command, None)["url_valid"])
        self.connect.assert_not_called()
        self.send.assert_not_called()

    def test_invalid_commands_never_start_an_automatic_run(self):
        for event in ({"mode": "publish_analysis"}, {"mode": "check_queue", "source_id": True},
                      {"mode": "publish_analysis", "source_id": 0}, {"mode": "publish_analysis", "source_id": True},
                      {"mode": "other"}, {**self.command, "limit": 1}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                ocr.handler(event, None)
        self.connect.assert_not_called()
        self.send.assert_not_called()

    def test_single_publication_preserves_ocr_and_is_idempotent(self):
        before = self.results.find_one()
        self.results.insert_one({**before, "_id": 1020, "analysis_event": {"id": "b"*24, "pending": True}})
        response = ocr.handler(self.command, None)
        self.assertEqual(response["queued"], 1)
        self.assertEqual(response["result"], "queued")
        after = self.results.find_one({"_id": 1019})
        event = after.pop("analysis_event")
        self.assertEqual(after, before)
        self.assertNotIn("pending", event)
        self.assertTrue(self.results.find_one({"_id": 1020})["analysis_event"]["pending"])
        self.assertEqual(ocr.handler(self.command, None)["result"], "event_exists")
        self.send.assert_called_once_with(1019, event["id"])

    def test_no_delivery_if_result_ineligible_or_changed(self):
        for fields, reason in (({"analysis": {}}, "already_analyzed"),
                               ({"analysis_claim": {}}, "analysis_claimed"),
                               ({"analysis_event": {"id": "b"*24, "pending": True}}, "event_exists"),
                               ({"status": "damaged_duplicate"}, "ocr_not_ready"),
                               ({"status": "processing"}, "ocr_not_ready"),
                               ({"source_sha256": "c"*64}, "source_mismatch"),
                               ({"pages": []}, "incomplete_or_changed")):
            before = self.results.find_one()
            self.results.update_one({}, {"$set": fields})
            with self.subTest(fields=fields):
                self.assertEqual(ocr.handler(self.command, None)["result"], reason)
                self.assertEqual(self.results.find_one(), {**before, **fields})
            self.results.replace_one({}, before)
        self.send.assert_not_called()

    def test_new_analysis_during_check_cannot_be_overwritten(self):
        old = self.db.sources.find_one
        def competing_worker(*args, **kwargs):
            self.results.update_one({}, {"$set": {"analysis": {"documents": []}}})
            return old(*args, **kwargs)
        with patch.object(self.db.sources, "find_one", side_effect=competing_worker):
            self.assertEqual(ocr.handler(self.command, None)["result"], "incomplete_or_changed")
        self.assertNotIn("analysis_event", self.results.find_one())
        self.send.assert_not_called()

    def test_failed_send_keeps_event_and_reports_only_http_status(self):
        self.send.side_effect = RuntimeError("YMQ SendMessage HTTP 403")
        response = ocr.handler(self.command, None)
        self.assertEqual(response["result"], "queue_failed")
        self.assertEqual(response["queue_error"], "HTTP 403")
        event = self.results.find_one()["analysis_event"]
        self.assertTrue(event["pending"])
        self.assertEqual(ocr.handler(self.command, None)["result"], "event_exists")
        self.send.assert_called_once_with(1019, event["id"])
