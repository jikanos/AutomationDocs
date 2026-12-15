"""OCR event delivery with an in-memory StoreDoc and no network calls."""

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import mongomock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr


class AnalysisDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient(tz_aware=True).db
        self.results = self.db.ocr_results
        self.source = {"_id": 1094, "file": {"mime_type": "application/pdf", "sha256": "a" * 64}}
        self.db.sources.insert_one(self.source.copy())
        self.vision = Mock()
        self.vision.recognize.return_value = [{"fullText": "sample"}]
        self.storage = Mock()
        self.enterContext(patch.object(ocr, "read_original", return_value=b"pdf"))
        self.enterContext(patch.object(ocr, "count_pages", return_value=1))
        self.send = self.enterContext(patch.object(ocr, "send_event"))

    def process(self, **options):
        return ocr.recognize_source(self.storage, self.vision, self.results, self.source, **options)

    def publish(self, source_id=None):
        summary = {"queued": 0, "queue_failed": 0}
        ocr.publish_pending(self.results, summary, source_id=source_id)
        return summary

    def pending_id(self):
        result = self.results.find_one({"_id": self.source["_id"]})
        self.assertNotIn("status", result)
        self.assertEqual(len(result["pages"]), result["page_count"])
        event = result["analysis_event"]
        self.assertIs(event["pending"], True)
        self.assertRegex(event["id"], r"^[a-f0-9]{24}$")
        return event["id"]

    def test_delivery_is_opt_in_and_does_not_backfill(self):
        self.assertEqual(self.process(), "written")
        before = self.results.find_one()
        self.assertNotIn("analysis_event", before)
        self.assertEqual(self.process(enqueue=True), "skipped")
        self.publish()
        self.send.assert_not_called()
        self.assertEqual(self.results.find_one(), before)

    def test_ready_record_includes_pending_event_before_any_send(self):
        self.assertEqual(self.process(enqueue=True), "written")
        event_id = self.pending_id()
        self.send.assert_not_called()
        self.assertEqual(self.publish()["queued"], 1)
        self.publish()
        self.send.assert_called_once_with(1094, event_id)
        event = self.results.find_one()["analysis_event"]
        self.assertEqual(event["id"], event_id)
        self.assertFalse(event.get("pending"))

    def test_reused_pages_have_their_own_event(self):
        self.db.sources.insert_one({**self.source, "_id": 7})
        original = {
            "_id": 7, "source_sha256": self.source["file"]["sha256"], "model": "page",
            "recognized_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "pages": [{"fullText": "reusable"}], "page_count": 1,
            "analysis_event": {"id": "c" * 24},
        }
        self.results.insert_one(original.copy())
        self.assertEqual(self.process(enqueue=True), "reused")
        event_id = self.pending_id()
        self.assertNotEqual(event_id, original["analysis_event"]["id"])
        self.assertEqual(self.results.find_one({"_id": 7}), original)
        self.publish()
        self.send.assert_called_once_with(1094, event_id)
        self.vision.recognize.assert_not_called()

    def test_ocr_error_never_publishes(self):
        self.vision.recognize.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.process(enqueue=True)
        self.assertEqual(self.results.find_one()["status"], "deferred")
        self.assertNotIn("analysis_event", self.results.find_one())
        self.publish()
        self.send.assert_not_called()

    def test_idle_timer_recovers_publish_failure_without_new_ocr(self):
        self.process(enqueue=True)
        event_id = self.pending_id()
        self.send.side_effect = [RuntimeError("queue unavailable"), None]
        self.assertEqual(self.publish()["queue_failed"], 1)
        self.assertEqual(self.pending_id(), event_id)
        env = dict(OCR_STOREDOC_HOSTS="db.example:27018", OCR_STOREDOC_DATABASE="db",
                   OCR_STOREDOC_USER="test", OCR_STOREDOC_PASSWORD="test",
                   OCR_ANALYZER_QUEUE_URL="https://message-queue.api.cloud.yandex.net/test/test/ocr-ready")
        with (patch.dict(ocr.os.environ, env), patch.object(ocr, "MongoClient") as client,
              patch.object(ocr, "configured_credentials", return_value=("test", "test")),
              patch.object(ocr, "VisionOCR", return_value=self.vision),
              patch.object(ocr, "select_sources", return_value=[])):
            client.return_value.__enter__.return_value.get_database.return_value = self.db
            summary = ocr.run(self.storage)
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["written"], 0)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual([c.args for c in self.send.call_args_list], [(1094, event_id)] * 2)
        self.assertFalse(self.results.find_one()["analysis_event"].get("pending"))
        self.vision.recognize.assert_called_once()

    def test_late_acknowledgement_cannot_clear_a_new_event(self):
        self.process(enqueue=True)
        old_id = self.pending_id()
        newer = {"id": "b" * 24, "pending": True}

        def replace_event(source_id, event_id):
            self.results.update_one({"_id": source_id}, {"$set": {"analysis_event": newer}})

        self.send.side_effect = replace_event
        self.publish()
        self.send.assert_called_once_with(1094, old_id)
        self.assertEqual(self.results.find_one()["analysis_event"], newer)

    def test_only_ready_unanalyzed_events_can_be_sent(self):
        self.process(enqueue=True)
        record = self.results.find_one()
        for source_id, changes in (
            (1093, {"analysis": {}}), (1095, {"status": "damaged_duplicate"}), (1096, {"status": "processing"}),
            (1097, {"status": "deferred"}), (1098, {"model": "table"}),
        ):
            self.results.insert_one({**record, "_id": source_id, **changes})
        self.publish()
        self.send.assert_called_once_with(1094, record["analysis_event"]["id"])

    def test_manual_publish_is_scoped_to_one_source(self):
        self.process(enqueue=True)
        record = self.results.find_one()
        self.results.insert_one({**record, "_id": 1095, "analysis_event": {"id": "d" * 24, "pending": True}})
        self.publish(source_id=1095)
        self.send.assert_called_once_with(1095, "d" * 24)
        self.assertEqual(self.pending_id(), record["analysis_event"]["id"])

    def test_manual_publish_accepts_any_positive_source_id(self):
        self.source = {**self.source, "_id": 1}
        self.db.sources.insert_one(self.source.copy())
        self.assertEqual(self.process(enqueue=True), "written")
        event_id = self.pending_id()
        self.assertEqual(self.publish(source_id=1)["queued"], 1)
        self.send.assert_called_once_with(1, event_id)

    def test_failure_after_another_sender_succeeded_keeps_event_acknowledged(self):
        self.process(enqueue=True)
        event_id = self.pending_id()

        def competing_publisher(source_id, event_id):
            self.results.update_one({"_id": source_id}, {"$unset": {"analysis_event.pending": ""}})
            raise TimeoutError()

        self.send.side_effect = competing_publisher
        self.publish()
        self.publish()
        self.send.assert_called_once_with(1094, event_id)
        self.assertEqual(self.results.find_one()["analysis_event"], {"id": event_id})
