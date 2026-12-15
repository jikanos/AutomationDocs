"""Exercise both queue contracts and the Cloud Functions handlers using local fixtures."""

from email.message import EmailMessage
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

import mongomock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "ocr" / "scripts"), str(ROOT / "receiver"), str(ROOT / "analyzer")]

import document_analyzer
import receiver
from receiver_core.gmail import Attachment
from receiver_core.storedoc import StoreDoc
import storedoc_ocr
from source_queue import QUEUE_EVENT


class IncomingPipeline(unittest.TestCase):
    def setUp(self):
        base = "https://message-queue.api.cloud.yandex.net/cloud/id/"
        arn = "yrn:yc:ymq:ru-central1:test:"
        self.enterContext(patch.dict(os.environ, {
            "RECEIVER_GMAIL_ACCOUNT": "reader@example.org", "RECEIVER_STORAGE_BUCKET": "originals",
            **{"RECEIVER_STOREDOC_" + key: "fake" for key in ("HOSTS", "DATABASE", "USER", "PASSWORD")},
            "RECEIVER_OCR_QUEUE_URL": base + "automationdocs-ocr", "OCR_SOURCE_QUEUE_ARN": arn + "automationdocs-ocr",
            "OCR_ANALYZER_QUEUE_URL": base + "document-analyzer", "ANALYZER_QUEUE_ARN": arn + "document-analyzer",
            "ANALYZER_STOREDOC_DATABASE": "db",
            **{f"{stage}_YMQ_{key}": "fixture" for stage in ("RECEIVER", "OCR")
               for key in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY")},
        }))
        self.ctx = SimpleNamespace(token={"access_token": "fixture"}, function_folder_id="test")
        self.sent = {}
        for module in ("receiver_core.ocr_queue", "analysis_queue"):
            http = self.enterContext(patch(module + ".HTTPSConnection")).return_value
            http.request.side_effect = self.deliver
            http.getresponse.return_value.status = 200
            http.getresponse.return_value.read.return_value = (
                b"<SendMessageResponse><SendMessageResult><MessageId>q</MessageId>"
                b"</SendMessageResult></SendMessageResponse>"
            )

    def deliver(self, method, path, *, body, headers):
        form = parse_qs(body.decode("ascii"))
        name = form["QueueUrl"][0].split("/")[-1]
        data = form["MessageBody"][0]
        if name == "automationdocs-ocr" and "source_id" in json.loads(data):
            self.assertIsNotNone(self.db.sources.find_one({"_id": json.loads(data)["source_id"]}))
        event = {"messages": [{
            "event_metadata": {"event_type": QUEUE_EVENT},
            "details": {"queue_id": "yrn:yc:ymq:ru-central1:test:" + name, "message": {"body": data}},
        }]}
        self.sent.setdefault(name, []).append(event)

    def test_probe_from_receiver_needs_no_storage_or_model(self):
        with patch.object(receiver, "execute", side_effect=AssertionError), patch.object(
            storedoc_ocr, "run", side_effect=AssertionError
        ):
            self.assertEqual(receiver.handler({"mode": "test_ocr_queue"}, None)["statusCode"], 200)
            result = storedoc_ocr.handler(self.sent["automationdocs-ocr"][0], None)
            self.assertEqual(result["result"], "ocr_queue_probe")
            self.assertTrue(result["analyzer_configured"])
            self.assertEqual(list(self.sent), ["automationdocs-ocr"])

    def test_repeat_receipt_duplicate_delivery_and_analysis(self):
        client = mongomock.MongoClient()
        self.db = client.db
        store = StoreDoc(client, "db", ocr_enabled=True)
        # Transactions and their session arguments are checked separately by the receiver tests.
        store._transaction = lambda write: write(None)
        store.prepare = Mock()
        self.db.counters.insert_many([{"_id": k, "sequence": 0} for k in ("receipts", "sources")])
        self.enterContext(patch.object(receiver, "storedoc_client"))
        self.enterContext(patch.object(receiver, "StoreDoc", return_value=store))
        self.enterContext(patch.object(receiver, "gmail_service"))
        storage = self.enterContext(patch.object(receiver, "ObjectStorage")).return_value
        storage.bucket = "originals"
        storage.store_and_verify.return_value = {"version_id": None}
        self.enterContext(patch("receiver_core.pipeline.report"))
        gmail = self.enterContext(patch.object(receiver, "Gmail")).return_value
        gmail.account.return_value = "reader@example.org"
        gmail.message_pages.return_value = [(["id"], False)]
        gmail.message.return_value = {"payload": {"parts": [{"filename": "test.pdf"}]}}
        gmail.raw.return_value = EmailMessage()
        gmail.raw.return_value.set_content("Test")
        gmail.receipt.return_value = {"origin": "gmail", "message_id": "id"}
        gmail.download_attachment.return_value = Attachment("test.pdf", "application/pdf", b"fixture")
        for expected in [1, 0]:
            report = json.loads(receiver.handler({}, self.ctx)["body"])
            self.assertEqual((report["ocr_queued"], report["ocr_pending"]), (expected, 0))
        self.assertEqual(len(self.sent["automationdocs-ocr"]), 1)
        message = self.sent["automationdocs-ocr"][0]
        self.assertEqual(json.loads(message["messages"][0]["details"]["message"]["body"]), {"source_id": 1})
        self.assertEqual(self.db.ocr_outbox.count_documents({}), 0)
        self.enterContext(patch.object(storedoc_ocr, "storedoc_database")).return_value.__enter__.return_value = self.db
        self.enterContext(patch.object(storedoc_ocr, "configured_credentials", return_value=("x", "y")))
        self.enterContext(patch.object(storedoc_ocr.CloudStorage, "get_object", return_value={"Body": BytesIO(b"fixture")}))
        self.enterContext(patch.object(storedoc_ocr, "count_pages", return_value=1))
        vision = self.enterContext(patch.object(storedoc_ocr, "VisionOCR")).return_value.recognize
        vision.return_value = [{"fullText": "Test"}]
        for expected in [1, 0]:
            result = storedoc_ocr.handler(message, self.ctx)
            self.assertEqual((result["written"], result["queued"]), (expected, expected))
        vision.assert_called_once()
        self.assertEqual(len(self.sent["document-analyzer"]), 1)
        job = self.sent["document-analyzer"][0]
        self.enterContext(patch.object(document_analyzer, "_connect")).return_value.__enter__.return_value = client
        model = self.enterContext(patch.object(document_analyzer, "analyze"))
        model.return_value = ({"documents": [{"from": 1, "to": 1}], "status": "completed"},
                              {"totalTokens": 1, "reasoningTokens": 0})
        self.assertEqual(document_analyzer.handler(job, self.ctx)["result"], "written")
        self.assertEqual(document_analyzer.handler(job, self.ctx)["result"], "already_analyzed")
        model.assert_called_once()
        self.assertEqual(storedoc_ocr.handler(message, self.ctx)["queued"], 0)
        self.assertEqual(self.db.ocr_results.find_one()["analysis"]["status"], "completed")
        self.assertEqual(len(self.sent["document-analyzer"]), 1)
