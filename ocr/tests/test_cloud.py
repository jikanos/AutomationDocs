import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import storedoc_ocr as ocr
from yandex_ocr import OCR_URL, VisionOCR


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(token={"access_token": "test"})

    @patch.object(ocr, "run")
    def test_timer_and_manual_invocations(self, run):
        run.return_value = {"failed": 0, "source_found": True}
        timer = {"messages": [{"details": {"payload": ""}}]}
        for event, expected in ((None, None), ({}, None), (timer, None), ({"source_id": 42}, 42)):
            with self.subTest(event=event):
                run.reset_mock()
                ocr.handler(event, self.context)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[1], expected)

    @patch.object(ocr, "run")
    def test_invalid_requests_do_not_start_ocr(self, run):
        for event in ([], "bad", {"source_id": 0}, {"source_id": True}, {"source_id": "42"}):
            with self.subTest(event=event), self.assertRaises(ValueError):
                ocr.handler(event, self.context)
        run.assert_not_called()

    def test_single_page_pdf_uses_async_api(self):
        client = VisionOCR("test", "test")
        with patch.object(client, "request", side_effect=[
            '{"id":"test-op","done":true}',
            '{"result":{"textAnnotation":{"fullText":"example"}}}',
        ]) as request:
            pages = client.recognize(b"pdf", "application/pdf", 1, ["*"], force_async=True)
        self.assertEqual(pages, [{"fullText": "example"}])
        self.assertEqual([call.args[0] for call in request.call_args_list], [
            OCR_URL + "recognizeTextAsync", OCR_URL + "getRecognition?operationId=test-op",
        ])

    def test_image_uses_synchronous_api(self):
        client = VisionOCR("test", "test")
        with patch.object(client, "request", return_value='{"result":{"textAnnotation":{"fullText":"image"}}}') as request:
            pages = client.recognize(b"png", "image/png", 1, ["*"])
        self.assertEqual(pages, [{"fullText": "image"}])
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], OCR_URL + "recognizeText")
