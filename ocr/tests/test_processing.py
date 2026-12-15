from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import mongomock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        self.results = mongomock.MongoClient(tz_aware=True).db.ocr_results
        self.source = {"_id": 8, "file": {"sha256": "abc", "mime_type": "application/pdf"}}
        self.storage = Mock()
        self.vision = Mock()
        self.vision.recognize.return_value = [{"fullText": "test"}]
        for name, value in (("read_original", b"pdf"), ("count_pages", 1)):
            stub = patch.object(ocr, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)

    def process(self, manual=False):
        return ocr.recognize_source(self.storage, self.vision, self.results, self.source, manual=manual)

    def expire(self):
        self.results.update_one({"_id": 8}, {"$set": {"until": ocr.datetime.now(ocr.timezone.utc)
                                                      - ocr.timedelta(minutes=1)}})

    def test_only_one_worker_calls_vision(self):
        def during_download(*args):
            row = self.results.find_one()
            self.assertEqual(row["status"], "processing")
            self.assertNotIn("pages", row)
            self.assertEqual(self.process(), "skipped")
            self.assertEqual(self.process(manual=True), "skipped")
            return b"pdf"

        ocr.read_original.side_effect = during_download
        self.assertEqual(self.process(), "written")
        self.assertEqual(self.process(manual=True), "skipped")
        self.vision.recognize.assert_called_once()
        row = self.results.find_one()
        self.assertEqual(set(row), {"_id", "source_sha256", "recognized_at", "model", "page_count", "pages"})
        self.assertEqual(row["pages"], [{"fullText": "test"}])
        self.assertEqual(self.results.count_documents({}), 1)

    def test_late_worker_cannot_write_or_release_another_claim(self):
        def take_over(*args, **kwargs):
            self.expire()
            self.new_owner = ocr.claim_source(self.results, self.source)
            return [{"fullText": "obsolete"}]

        self.vision.recognize.side_effect = take_over
        with self.assertRaises(RuntimeError):
            self.process()
        self.assertIsNotNone(self.new_owner)
        self.assertIsNotNone(self.results.find_one(self.new_owner))
        self.assertNotIn("pages", self.results.find_one())

    def test_automatic_retry_after_delay(self):
        self.vision.recognize.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.process()
        row = self.results.find_one()
        self.assertEqual(row["status"], "deferred")
        self.assertNotIn("claim_id", row)
        self.assertNotIn("pages", row)
        self.assertEqual(self.process(), "skipped")
        self.expire()
        self.vision.recognize.side_effect = None
        self.assertEqual(self.process(), "written")

    def test_manual_retry_keeps_old_pages_until_success(self):
        self.results.insert_one({"_id": 8, "source_sha256": "abc", "model": "table", "pages": ["old"]})
        self.vision.recognize.side_effect = ValueError()
        with self.assertRaises(ValueError):
            self.process()
        self.assertEqual(self.results.find_one()["pages"], ["old"])
        self.vision.recognize.side_effect = None
        self.assertEqual(self.process(manual=True), "written")
        self.assertEqual(self.results.find_one()["model"], "page")

    def test_confirmed_damaged_duplicate_is_never_retried(self):
        duplicate = {
            "_id": 8, "source_sha256": "abc", "status": "damaged_duplicate",
            "duplicate_of": 7, "duplicate_of_sha256": "def",
            "reason": "truncated_pdf", "missing_bytes": 100,
        }
        self.results.insert_one(duplicate.copy())
        for manual in (False, True):
            with self.subTest(manual=manual):
                self.assertEqual(self.process(manual=manual), "skipped")
                self.assertEqual(self.results.find_one({"_id": 8}), duplicate)
        ocr.read_original.assert_not_called()
        self.vision.recognize.assert_not_called()

    def test_hash_conflict_is_never_overwritten(self):
        previous = {"_id": 8, "source_sha256": "other", "model": "page"}
        self.results.insert_one(previous)
        with self.assertRaises(ValueError):
            self.process(manual=True)
        self.assertEqual(self.results.find_one(), previous)
        self.vision.recognize.assert_not_called()
