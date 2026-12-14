import sys
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "yandex"))
from receiver_core import pipeline
from receiver_core.gmail import Attachment


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.gmail = Mock()
        self.gmail.account.return_value = "test@example.org"
        self.gmail.message_pages.return_value = [(["m1"], False)]
        self.gmail.message.return_value = {"payload": {
            "headers": [{"name": "Subject", "value": "Test message"}],
            "parts": [{"filename": "file.pdf"}],
        }}
        self.gmail.raw.return_value = EmailMessage()
        self.gmail.raw.return_value.set_content('Body')
        self.gmail.receipt.return_value = {"message_id": "m1"}
        self.file = Attachment("file.pdf", "application/pdf", b"sample")
        self.gmail.download_attachment.return_value = self.file
        self.db = Mock()
        self.db.processed.return_value = set()
        self.db.reserve_source.return_value = 42
        self.storage = Mock(bucket="originals")
        self.storage.store_and_verify.return_value = {"version_id": None}

    def receive(self, words=()):
        with patch.object(pipeline, "report"):
            return pipeline.run(self.gmail, account="test@example.org", limit=1,
                                query="has:attachment", database=self.db,
                                storage=self.storage, stop_words=words)

    def test_original(self):
        self.assertEqual(self.receive()["sources_written"], 1)
        self.db.reserve_source.assert_called_once_with("m1", 1)
        self.storage.store_and_verify.assert_called_once_with(
            "42/file.pdf", self.file, self.file.sha256)
        self.db.register.assert_called_once_with({"message_id": "m1"}, [(42, {
            "filename": "file.pdf", "mime_type": "application/pdf", "size_bytes": 6,
            "bucket": "originals", "object_key": "42/file.pdf", "sha256": self.file.sha256,
        })])

    def test_repeat(self):
        self.db.processed.return_value = {"m1"}
        self.assertEqual(self.receive()["messages_skipped"], 1)
        self.gmail.message.assert_not_called()
        self.db.register.assert_not_called()

    def test_stop_word(self):
        self.assertEqual(self.receive(("test",))["messages_filtered"], 1)
        self.gmail.download_attachment.assert_not_called()
        self.db.register.assert_called_once_with({"message_id": "m1"}, [])

    def test_small_image(self):
        self.gmail.download_attachment.return_value = Attachment("logo.png", "image/png", b"png")
        with patch.object(pipeline, "image_dimensions", return_value=(199, 300)):
            self.assertEqual(self.receive()["files_filtered"], 1)
        self.db.reserve_source.assert_not_called()
        self.db.register.assert_called_once_with({"message_id": "m1"}, [])

    def test_storage_failure_prevents_registration(self):
        self.storage.store_and_verify.side_effect = OSError("upload failed")
        result = self.receive()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["storage_failures"], 1)
        self.db.register.assert_not_called()
