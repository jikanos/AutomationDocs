"""Offline receiver -> outbox -> YMQ tests. No Gmail, database or HTTP calls."""

import json
import os
import unittest
from datetime import datetime
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs

import receiver
from receiver_core import ocr_queue as queue
from receiver_core.diagnostics import ReceiverError
from receiver_core.storedoc import StoreDoc


class ReceiverQueueTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://message-queue.api.cloud.yandex.net/cloud/id/automationdocs-ocr"
        self.enterContext(patch.dict(os.environ, {
            queue.URL: self.url, queue.ACCESS_ID: "fake-id", queue.SECRET: "fake-secret",
        }, clear=True))
        self.https = self.enterContext(patch.object(queue, "HTTPSConnection"))
        self.http = self.https.return_value
        self.response = self.http.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = (
            b'<SendMessageResponse xmlns="urn:ymq"><SendMessageResult>'
            b'<MessageId>ok</MessageId></SendMessageResult></SendMessageResponse>'
        )
        self.report = self.enterContext(patch.object(queue, "report"))

    def payload(self):
        args = self.http.request.call_args
        self.assertEqual(args.args, ("POST", "/"))
        self.assertIn("AWS4-HMAC-SHA256", args.kwargs["headers"]["Authorization"])
        form = parse_qs(args.kwargs["body"].decode("ascii"))
        self.assertEqual(form["Action"], ["SendMessage"])
        self.assertEqual(form["QueueUrl"], [self.url])
        return json.loads(form["MessageBody"][0])

    def test_only_numeric_id_sent(self):
        queue.send_source(18)
        self.https.assert_called_once_with("message-queue.api.cloud.yandex.net", timeout=5)
        self.assertEqual(self.payload(), {"source_id": 18})

    def test_diagnostics_and_probe_do_not_start_import(self):
        with patch.object(receiver, "execute") as execute:
            report = receiver.handler({"mode": "check_ocr_queue"}, None)
            info = json.loads(report["body"])
            self.assertTrue(info["queue_configured"])
            self.assertEqual(info["queue_name"], "automationdocs-ocr")
            self.assertNotIn("fake-", report["body"])
            self.assertNotIn(self.url, report["body"])
            self.https.assert_not_called()
            for event in ({"mode": "test_ocr_queue", "source_id": 12},
                          {"mode": "check_ocr_queue", "other": 1}, {"mode": "bad"}):
                self.assertEqual(receiver.handler(event, None)["statusCode"], 502)
            self.https.assert_not_called()
            result = receiver.handler({"mode": "test_ocr_queue"}, None)
            self.assertEqual(result["statusCode"], 200)
            self.assertEqual(json.loads(result["body"])["ocr_queued"], 1)
            self.assertEqual(self.payload(), {"probe": "ocr-v1"})
            self.http.request.assert_called_once()
            execute.assert_not_called()

    def test_disabled_or_invalid_parameters_never_call_http(self):
        for sid in (0, -1, 2**63, True, "4", None):
            with self.subTest(sid=sid), self.assertRaises(ReceiverError):
                queue.send_source(sid)
        for url in ("", self.url + ".fifo", self.url + "/other", self.url + "?token=private",
                    self.url + "-dlq", self.url.replace("automationdocs-ocr", "document-analyzer"),
                    self.url.replace(".net/", ".net.example.org/")):
            with self.subTest(url=url), patch.dict(os.environ, {queue.URL: url}):
                self.assertFalse(queue.queue_diagnostics()["queue_configured"])
                with self.assertRaises(ReceiverError):
                    queue.send_source(1)
        for missing in (queue.SECRET, queue.ACCESS_ID):
            with patch.dict(os.environ, {missing: " "}):
                self.assertEqual(queue.queue_diagnostics()["missing"], [missing])
                with self.assertRaises(ReceiverError):
                    queue.send_probe()
        self.https.assert_not_called()

    def test_unconfirmed_delivery_and_sanitized_errors(self):
        self.response.read.return_value = b"<SendMessageResponse>fake-secret</SendMessageResponse>"
        for status in (200, 307, 403, 503):
            with self.subTest(status=status):
                self.response.status = status
                result = receiver.handler({"mode": "test_ocr_queue"}, None)
                self.assertEqual(result["statusCode"], 502)
                self.assertEqual(json.loads(result["body"])["ocr_queued"], 0)
                self.assertNotIn("fake-", result["body"])
        self.http.request.side_effect = TimeoutError("fake-secret")
        with self.assertRaisesRegex(ReceiverError, "^ocr_queue_send_failed$"):
            queue.send_source(2)

    def store(self, enabled=True):
        client = Mock()
        db = client.get_database.return_value = {}
        for name in ("sources", "receipts", "counters", "source_reservations", "ocr_outbox"):
            db[name] = Mock()
        store = StoreDoc(client, "test", ocr_enabled=enabled)
        store.receipts.find_one.return_value = None
        store.counters.find_one_and_update.return_value = {"sequence": 999}
        self.session = object()
        store._transaction = lambda write: write(self.session)
        return store

    def test_registration_reserves_only_new_supported_files_in_same_transaction(self):
        store = self.store()
        inputs = [("application/pdf", 1), ("image/jpeg", 10_000_000), ("image/png", 5),
                  ("text/plain", 5), ("application/pdf", 0), ("image/png", 10_000_001)]
        files = [(n, {"mime_type": mime, "size_bytes": size})
                 for n, (mime, size) in enumerate(inputs, 1)]
        receipt = {"origin": "gmail", "message_id": "A"}
        self.assertTrue(store.register(receipt, files))
        store.sources.insert_many.assert_called_once_with(
            [{"_id": n, "receipt_id": 999, "file": file} for n, file in files], session=self.session)
        jobs = store.ocr_outbox.insert_many.call_args
        self.assertIs(jobs.kwargs["session"], self.session)
        self.assertEqual([j["_id"] for j in jobs.args[0]], [1, 2, 3])
        self.assertTrue(all(isinstance(j["available_at"], datetime) for j in jobs.args[0]))
        self.assertTrue(store.register(dict(receipt, message_id="B"), []))
        store.receipts.find_one.return_value = {"_id": 999}
        self.assertFalse(store.register(receipt, files))
        store.ocr_outbox.insert_many.assert_called_once()
        self.https.assert_not_called()

    def test_disabled_no_outbox(self):
        store = self.store(enabled=False)
        self.assertIsNone(store.ocr_outbox)
        self.assertTrue(store.register({"origin": "gmail", "message_id": "A"},
                                       [(4, {"mime_type": "image/png", "size_bytes": 4})]))
        self.https.assert_not_called()

    def test_only_confirmed_jobs_removed_and_failures_do_not_block_following_sources(self):
        outbox = Mock()
        outbox.find_one_and_update.side_effect = [{"_id": 1}, {"_id": 2}, None]
        outbox.count_documents.return_value = 1
        self.http.request.side_effect = [TimeoutError("fake-secret"), None]
        report = queue.flush_outbox(outbox)
        self.assertEqual([report[k] for k in ("ocr_queued", "ocr_queue_failed", "ocr_pending")],
                         [1, 1, 1])
        outbox.delete_one.assert_called_once_with({"_id": 2})
        match, update = outbox.find_one_and_update.call_args.args
        self.assertGreater(update["$set"]["available_at"], match["available_at"]["$lte"])
        self.assertNotIn("fake-", str(self.report.call_args))
        outbox.find_one_and_update.side_effect = [{"_id": 1}, None]
        outbox.count_documents.return_value = 0
        self.http.request.side_effect = None
        self.assertEqual(queue.flush_outbox(outbox)["ocr_pending"], 0)
        self.assertEqual(outbox.delete_one.call_args_list, [call({"_id": 2}), call({"_id": 1})])

    def test_bound_and_database_failure(self):
        outbox = Mock()
        outbox.find_one_and_update.return_value = {"_id": 7}
        outbox.count_documents.return_value = 1
        with patch.object(queue, "MAX_BATCH", 2):
            self.assertEqual(queue.flush_outbox(outbox)["ocr_queued"], 2)
        with patch.object(queue.time, "monotonic", side_effect=[0, 100]):
            self.assertEqual(queue.flush_outbox(outbox)["ocr_queued"], 0)
        outbox.find_one_and_update.side_effect = RuntimeError("fake-secret")
        result = queue.flush_outbox(outbox)
        self.assertEqual(result["ocr_queue_error"], "ocr_outbox_failed")
        self.assertNotIn("fake-", str(result))

    def test_empty_gmail_run_flushes_pending_and_does_not_fail_on_ymq_error(self):
        os.environ.update({
            "RECEIVER_GMAIL_ACCOUNT": "test@example.org", "RECEIVER_STORAGE_BUCKET": "originals",
            **{"RECEIVER_STOREDOC_" + key: "fake" for key in ("HOSTS", "DATABASE", "USER", "PASSWORD")},
        })
        for name in ("storedoc_client", "gmail_service", "Gmail", "ObjectStorage"):
            self.enterContext(patch.object(receiver, name))
        gmail = receiver.Gmail.return_value
        gmail.account.return_value = os.environ["RECEIVER_GMAIL_ACCOUNT"]
        gmail.message_pages.return_value = []
        self.enterContext(patch("receiver_core.pipeline.report"))
        db = self.enterContext(patch.object(receiver, "StoreDoc")).return_value
        db.ocr_outbox.find_one_and_update.side_effect = [{"_id": 1}, None]
        db.ocr_outbox.count_documents.return_value = 1
        self.response.status = 429
        result = json.loads(receiver.handler({}, None)["body"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["messages_matched"], 0)
        self.assertEqual(result["ocr_queue_error"], "ocr_queue_http_429")
        self.assertEqual(result["ocr_pending"], 1)
        db.ocr_outbox.delete_one.assert_not_called()
