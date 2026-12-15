"""Exercise OCR -> Message Queue -> Analyzer locally without contacting any service."""

import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import mongomock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "ocr" / "scripts"), str(ROOT / "analyzer")]

import document_analyzer as worker
import storedoc_ocr as ocr


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.source = {"_id": 45, "file": {"mime_type": "application/pdf", "sha256": "a"*64}}
        self.db.sources.insert_one(self.source.copy())
        self.enterContext(patch.dict(os.environ, {
            "OCR_ANALYZER_QUEUE_URL": "https://message-queue.api.cloud.yandex.net/cloud/test/jobs",
            "OCR_YMQ_ACCESS_KEY_ID": "fake", "OCR_YMQ_SECRET_ACCESS_KEY": "fake",
            "ANALYZER_QUEUE_ARN": "yrn:yc:ymq:ru-central1:test:jobs",
            "ANALYZER_STOREDOC_DATABASE": "db",
        }))
        self.enterContext(patch.object(ocr, "read_original", return_value=b"fake"))
        self.enterContext(patch.object(ocr, "count_pages", return_value=1))
        self.vision = Mock()
        self.vision.recognize.return_value = [{"fullText": "Акт об оказании услуг"}]
        self.http = self.enterContext(patch("analysis_queue.HTTPSConnection")).return_value
        self.http.getresponse.return_value.status = 200
        self.http.getresponse.return_value.read.return_value = (
            b"<SendMessageResponse><SendMessageResult><MessageId>q1</MessageId></SendMessageResult></SendMessageResponse>"
        )
        self.assertEqual(ocr.recognize_source(Mock(), self.vision, self.db.ocr_results,
                                              self.source, enqueue=True), "written")
        ocr.publish_pending(self.db.ocr_results, {})
        request = self.http.request.call_args.kwargs
        body = parse_qs(request["body"].decode("ascii"))["MessageBody"][0]
        self.assertEqual(set(json.loads(body)), {"source_id", "event_id"})
        self.event = {"messages": [{
            "event_metadata": {"event_type": "yandex.cloud.events.messagequeue.QueueMessage"},
            "details": {"queue_id": os.environ["ANALYZER_QUEUE_ARN"], "message": {"body": body}},
        }]}
        self.context = SimpleNamespace(token={"access_token": "test"}, function_folder_id="test")
        self.connect = self.enterContext(patch.object(worker, "_connect"))
        self.connect.return_value.__enter__.return_value.__getitem__.return_value = self.db
        self.call = self.enterContext(patch("analyzer_core.ai_studio.urlopen"))

    def invoke(self):
        return worker.handler(self.event, self.context)

    def reply(self):
        answer = {"documents": [{"from": 1, "to": 1, "title": "Акт", "type": "act", "counterparty": None,
                                 "document_date": None, "content_type": "text", "table_pages": []}]}
        data = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20,
                      "completion_tokens_details": {"reasoning_tokens": 0}},
        }
        return io.BytesIO(json.dumps(data).encode())

    def test_delivery_during_analysis_and_after_completion(self):
        def during_request(*args, **kwargs):
            with self.assertRaisesRegex(RuntimeError, "busy_or_changed"):
                self.invoke()
            return self.reply()
        self.call.side_effect = during_request
        self.assertEqual(self.invoke()["result"], "written")
        self.assertEqual(self.invoke()["result"], "already_analyzed")
        self.call.assert_called_once()
        self.vision.recognize.assert_called_once()
        stored = self.db.ocr_results.find_one()
        self.assertEqual(stored["pages"], self.vision.recognize.return_value)
        self.assertEqual(stored["analysis"]["documents"][0]["category"], "transactions")
        self.assertNotIn("review_items", stored["analysis"])
        self.assertEqual(json.loads(stored["analysis"]["raw_response"])["documents"][0]["type"], "act")
        self.assertNotIn("analysis_event", stored)
        self.assertNotIn("analysis_claim", stored)

    def test_model_timeout_preserves_event_for_retry_then_clears_error(self):
        results = self.db.ocr_results
        event_id = results.find_one()["analysis_event"]["id"]
        self.call.side_effect = [TimeoutError("private"), self.reply()]
        with self.assertRaisesRegex(RuntimeError, "network_error_TimeoutError"):
            self.invoke()
        failed = results.find_one()
        self.assertNotIn("analysis", failed)
        self.assertNotIn("analysis_claim", failed)
        self.assertEqual(failed["analysis_error"], "network_error_TimeoutError")
        self.assertEqual(failed["analysis_event"]["id"], event_id)
        self.assertEqual(worker.handler({"source_id": 45}, None)["analysis_status"], "failed")
        self.assertEqual(self.invoke()["analysis_status"], "completed")
        final = results.find_one()
        self.assertNotIn("analysis_error", final)
        self.assertNotIn("analysis_event", final)
        self.assertEqual(final["analysis"]["status"], "completed")
        self.assertEqual(final["analysis"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(self.invoke()["result"], "already_analyzed")
        self.assertEqual(self.call.call_count, 2)

    def test_takeover_and_late_answer(self):
        results = self.db.ocr_results
        expired = datetime.now(timezone.utc) - timedelta(minutes=1)
        results.update_one({}, {"$set": {"analysis_claim": {"until": expired, "id": "previous"}}})
        def during_request(*args, **kwargs):
            results.update_one({}, {"$set": {"analysis_claim.id": "new-owner"}})
            return self.reply()
        self.call.side_effect = during_request
        with self.assertRaisesRegex(RuntimeError, "snapshot_changed"):
            self.invoke()
        self.assertEqual(results.find_one()["analysis_claim"]["id"], "new-owner")
        self.assertNotIn("analysis", results.find_one())
