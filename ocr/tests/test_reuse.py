from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import mongomock
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr


class ReuseTests(unittest.TestCase):
    def setUp(self):
        image = BytesIO()
        Image.new("RGB", (4, 4), "white").save(image, format="PNG")
        self.content = image.getvalue()
        self.file = {
            "bucket": "test", "object_key": "13/test.png", "version_id": "v1",
            "mime_type": "image/png", "size_bytes": len(self.content),
            "sha256": sha256(self.content).hexdigest(),
        }
        self.source = {"_id": 13, "file": self.file}
        self.db = mongomock.MongoClient(tz_aware=True).db
        self.db.sources.insert_many([self.source, {"_id": 10, "file": {**self.file, "object_key": "10/other.png"}}])
        self.results = self.db.ocr_results
        self.original = {
            "_id": 10, "source_sha256": self.file["sha256"], "model": "page",
            "recognized_at": datetime(2026, 1, 1, tzinfo=timezone.utc), "page_count": 1,
            "pages": [{"fullText": "old", "blocks": [{"lines": [{"words": [{"text": "old"}]}]}]}],
        }
        self.results.insert_one(self.original)
        self.storage = Mock()
        self.storage.get_object.side_effect = lambda **params: {"Body": BytesIO(self.content)}
        self.vision = Mock()
        self.vision.recognize.return_value = [{"fullText": "new"}]

    def process(self):
        return ocr.recognize_source(self.storage, self.vision, self.results, self.source)

    def test_reuse_verified_file_once_and_preserve_original(self):
        self.results.update_one({"_id": 10}, {"$set": {"unrelated": True}})
        self.assertEqual(self.process(), "reused")
        self.assertEqual(self.process(), "skipped")
        self.storage.get_object.assert_called_once_with(Bucket="test", Key="13/test.png", VersionId="v1")
        self.vision.recognize.assert_not_called()
        self.assertEqual(self.results.find_one({"_id": 13}), {**self.original, "_id": 13})
        self.assertEqual(self.results.find_one({"_id": 10}), {**self.original, "unrelated": True})

    def test_invalid_or_incompatible_results_require_recognition(self):
        for changes in ({"source_sha256": "other"}, {"model": "table"}, {"status": "deferred"},
                        {"status": "processing", "until": datetime.now(timezone.utc) - timedelta(minutes=1)},
                        {"page_count": 2}, {"pages": []}, {"pages": [None]}, {"recognized_at": None}):
            with self.subTest(changes=changes):
                self.results.delete_one({"_id": 13})
                self.results.replace_one({"_id": 10}, {**self.original, **changes})
                self.vision.reset_mock()
                self.assertEqual(self.process(), "written")
                self.vision.recognize.assert_called_once()
                self.assertEqual(self.results.find_one({"_id": 13})["pages"], [{"fullText": "new"}])

    def test_modified_bytes_never_reuse_recognition(self):
        self.content = b"?" + self.content[1:]
        with self.assertRaises(ValueError):
            self.process()
        self.vision.recognize.assert_not_called()
        self.assertNotIn("pages", self.results.find_one({"_id": 13}))

    def test_busy_duplicate_then_reuse(self):
        self.results.update_one({"_id": 10}, {"$set": {
            "status": "processing", "until": datetime.now(timezone.utc) + timedelta(minutes=10)}})
        self.assertEqual(self.process(), "skipped")
        self.assertEqual(self.results.find_one({"_id": 13})["status"], "deferred")
        self.results.replace_one({"_id": 10}, self.original)
        self.results.update_one({"_id": 13}, {"$set": {"until": datetime.now(timezone.utc) - timedelta(seconds=1)}})
        self.assertEqual(self.process(), "reused")
        self.vision.recognize.assert_not_called()

    def test_reused_is_included_in_written(self):
        env = dict(OCR_STOREDOC_HOSTS="db.example:27018", OCR_STOREDOC_DATABASE="db",
                   OCR_STOREDOC_USER="test", OCR_STOREDOC_PASSWORD="test")
        with patch.dict(ocr.os.environ, env), patch.object(ocr, "MongoClient") as client, \
                patch.object(ocr, "configured_credentials", return_value=("test", "test")), \
                patch.object(ocr, "VisionOCR", return_value=self.vision):
            client.return_value.__enter__.return_value.get_database.return_value = self.db
            summary = ocr.run(self.storage, source_id=13)
        self.assertEqual(summary, {"written": 1, "reused": 1, "skipped": 0, "failed": 0, "source_found": True})
        self.vision.recognize.assert_not_called()
