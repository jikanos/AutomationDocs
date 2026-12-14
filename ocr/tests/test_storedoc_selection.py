import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr


class SelectionTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(ocr.os.environ, OCR_STOREDOC_HOSTS="db.example:27018",
                         OCR_STOREDOC_DATABASE="test", OCR_STOREDOC_USER="test",
                         OCR_STOREDOC_PASSWORD="test")
        env.start()
        self.addCleanup(env.stop)
        for name in ("configured_credentials", "VisionOCR", "MongoClient"):
            mock = patch.object(ocr, name)
            mock.start()
            self.addCleanup(mock.stop)
        ocr.configured_credentials.return_value = ("test", "test")
        self.db = ocr.MongoClient.return_value.__enter__.return_value.get_database.return_value
        self.storage = MagicMock()
        self.source = {"_id": 5, "file": {"sha256": "abc"}}

    def test_empty_queue(self):
        self.db.sources.aggregate.return_value = []
        self.assertEqual(ocr.run(self.storage), dict(source_found=False, skipped=0, written=0, failed=0))
        self.db.sources.find.assert_not_called()
        self.storage.get_object.assert_not_called()

    def test_auto_limit_and_recheck(self):
        self.db.sources.aggregate.return_value = [self.source]
        self.db.ocr_results.update_one.side_effect = ocr.DuplicateKeyError("busy")
        self.db.ocr_results.find_one.return_value = {"model": "page", "source_sha256": "abc"}
        self.assertEqual(ocr.run(self.storage, limit=3)["skipped"], 1)
        pipeline = self.db.sources.aggregate.call_args.args[0]
        self.assertIn({"$limit": 3}, pipeline)
        self.storage.get_object.assert_not_called()

    def test_manual_repeat(self):
        self.db.sources.find.return_value = [self.source]
        self.db.ocr_results.update_one.side_effect = ocr.DuplicateKeyError("busy")
        self.db.ocr_results.find_one.return_value = {"model": "page", "source_sha256": "abc"}
        self.assertEqual(ocr.run(self.storage, source_id=5)["skipped"], 1)
        self.assertEqual(self.db.sources.find.call_args.args[0]["_id"], 5)
        self.db.sources.aggregate.assert_not_called()
        self.storage.get_object.assert_not_called()

    def test_conflict_preserves_result(self):
        self.db.sources.aggregate.return_value = [self.source]
        self.db.ocr_results.update_one.side_effect = ocr.DuplicateKeyError("busy")
        self.db.ocr_results.find_one.return_value = {"model": "page", "source_sha256": "other"}
        self.assertEqual(ocr.run(self.storage)["failed"], 1)
        self.db.ocr_results.replace_one.assert_not_called()
        self.storage.get_object.assert_not_called()
