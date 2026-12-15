import json
import os
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import analysis_queue as queue


URL = "https://message-queue.api.cloud.yandex.net/b1g00000000000000001/dj600000000000000002/ocr-ready"
EVENT_ID = "0123456789abcdef01234567"
OK = b"<SendMessageResponse><SendMessageResult><MessageId>accepted</MessageId></SendMessageResult></SendMessageResponse>"


class AnalysisQueueTests(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch.object(queue, "HTTPSConnection"))
        self.client = self.connect.return_value
        self.response = self.client.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = OK
        self.enterContext(patch.dict(os.environ, {
            "OCR_ANALYZER_QUEUE_URL": URL,
            "OCR_YMQ_ACCESS_KEY_ID": "example-access",
            "OCR_YMQ_SECRET_ACCESS_KEY": "example-secret",
        }))

    @patch.object(queue, "_signed_headers", return_value={"Authorization": "example"})
    def test_sends_only_identifiers_in_a_single_query_request(self, sign):
        self.assertIsNone(queue.send_event(7, EVENT_ID))
        self.connect.assert_called_once_with("message-queue.api.cloud.yandex.net", timeout=5)
        self.client.request.assert_called_once()
        self.assertEqual(self.client.request.call_args.args, ("POST", "/"))
        args = self.client.request.call_args.kwargs
        self.assertEqual(args["headers"], sign.return_value)
        sign.assert_called_once_with(args["body"], "example-access", "example-secret")
        form = parse_qs(args["body"].decode("ascii"), strict_parsing=True)
        self.assertEqual(json.loads(form.pop("MessageBody")[0]), {"source_id": 7, "event_id": EVENT_ID})
        self.assertEqual(form, {"Action": ["SendMessage"], "Version": ["2012-11-05"], "QueueUrl": [URL]})
        self.client.close.assert_called_once()

    @unittest.skipUnless(find_spec("botocore"), "Optional local test of real botocore signing")
    def test_botocore_signature_and_namespaced_response(self):
        self.response.read.return_value = OK.replace(b"<SendMessageResponse>", b'<SendMessageResponse xmlns="urn:ymq">')
        queue.send_event(7, EVENT_ID)
        headers = self.client.request.call_args.kwargs["headers"]
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertTrue(headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=example-access/"))
        self.assertIn("/ru-central1/sqs/aws4_request", headers["Authorization"])
        self.assertNotIn("example-secret", str(headers))

    def test_invalid_identifiers_never_reach_network(self):
        for source in (0, -1, 2**63, 1.0, True, None, "1"):
            with self.subTest(source=source), self.assertRaises(ValueError):
                queue.send_event(source, EVENT_ID)
        for event in (None, 42, "a"*23, "a"*25, "z"*24, EVENT_ID + "\n"):
            with self.subTest(event=event), self.assertRaises(ValueError):
                queue.send_event(1, event)
        self.connect.assert_not_called()

    def test_rejects_nonstandard_or_untrusted_urls(self):
        for url in ("", URL.replace("https:", "http:"), URL.replace(".net/", ".net.bad/"),
                    URL.replace(".net/", ".net@other.example/"), URL + ".fifo", URL + "?t=1",
                    URL + "#fragment", URL + "/extra", URL + "%2F", URL + "x"*80):
            os.environ["OCR_ANALYZER_QUEUE_URL"] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                queue.send_event(1, EVENT_ID)
        self.connect.assert_not_called()

    def test_missing_keys_never_fall_back_to_default_aws_profile(self):
        for key in ("OCR_YMQ_ACCESS_KEY_ID", "OCR_YMQ_SECRET_ACCESS_KEY"):
            with self.subTest(key=key), patch.dict(os.environ, {key: " "}), self.assertRaises(ValueError):
                queue.send_event(1, EVENT_ID)
        self.connect.assert_not_called()

    @patch.object(queue, "_signed_headers", return_value={})
    def test_delivery_requires_nonempty_message_id_in_success_response(self, sign):
        for reply in (b"", b"not xml", b"<Error><MessageId>wrong</MessageId></Error>", OK.replace(b"accepted", b" ")):
            self.response.read.return_value = reply
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                queue.send_event(1, EVENT_ID)

    @patch.object(queue, "_signed_headers", return_value={})
    def test_redirect_is_not_followed(self, sign):
        self.response.status = 307
        with self.assertRaisesRegex(RuntimeError, "HTTP 307"):
            queue.send_event(1, EVENT_ID)
        self.client.request.assert_called_once()
        self.response.read.assert_not_called()
        self.client.close.assert_called_once()

    @patch.object(queue, "_signed_headers", return_value={})
    def test_errors_do_not_leak_secrets_or_retry(self, sign):
        self.client.request.side_effect = TimeoutError("example-secret")
        with self.assertRaises(RuntimeError) as failure:
            queue.send_event(1, EVENT_ID)
        self.assertTrue(failure.exception.__suppress_context__)
        self.assertNotIn("example-secret", str(failure.exception))
        self.client.request.assert_called_once()
        self.client.close.assert_called_once()
