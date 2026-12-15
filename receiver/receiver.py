"""Точка входа приёмщика Gmail для Yandex Cloud Functions."""

import json
import os
import re
import sys

from receiver_core import ocr_queue
from receiver_core.diagnostics import ReceiverError, error_summary, report
from receiver_core.gmail import Gmail, gmail_service
from receiver_core.object_storage import ObjectStorage
from receiver_core.pipeline import run
from receiver_core.storedoc import StoreDoc, storedoc_client


def execute(context=None):
    stage = "configuration"
    try:
        account = os.environ["RECEIVER_GMAIL_ACCOUNT"].strip().casefold()
        gmail_filter = os.environ.get("RECEIVER_GMAIL_QUERY", "").strip()
        query = f"has:attachment ({gmail_filter})" if gmail_filter else "has:attachment"
        stop_words = tuple(
            " ".join(value.casefold().split())
            for value in re.split(r"[;\n]", os.environ.get("RECEIVER_GMAIL_STOP_WORDS", ""))
            if value.strip()
        )
        limit = int(os.environ.get("RECEIVER_LIMIT", "1"))
        if not account or not 1 <= limit <= 500:
            raise ReceiverError("Gmail account and a message limit between 1 and 500 are required")
        bucket = os.environ.get("RECEIVER_STORAGE_BUCKET", "").strip()
        max_pages = int(os.environ.get("RECEIVER_MAX_PAGES", "10"))
        if not 1 <= max_pages <= 50:
            raise ReceiverError("Gmail scan page limit must be between 1 and 50")
        fields = ("HOSTS", "DATABASE", "USER", "PASSWORD")
        configured = [
            os.environ.get(f"RECEIVER_STOREDOC_{field}", "").strip() not in ("", "null")
            for field in fields
        ]
        if (bucket or any(configured)) and (not bucket or not all(configured)):
            raise ReceiverError("StoreDoc and Object Storage must be configured together")
        enqueue = ocr_queue.enabled()
        if enqueue and not bucket:
            raise ReceiverError("OCR queue requires StoreDoc and Object Storage")
        if bucket:
            token = (getattr(context, "token", None) or {}).get("access_token")
            storage = ObjectStorage(bucket, token)
            stage = "storedoc"
            with storedoc_client() as client:
                database = StoreDoc(client, os.environ["RECEIVER_STOREDOC_DATABASE"], ocr_enabled=enqueue)
                database.prepare()
                stage = "receive"
                try:
                    with gmail_service() as service:
                        summary = run(Gmail(service), account=account, query=query, limit=limit,
                                      storage=storage, database=database, max_pages=max_pages,
                                      stop_words=stop_words)
                finally:
                    # A previously committed job can be sent even when Gmail is unavailable.
                    delivery = ocr_queue.flush_outbox(database.ocr_outbox) if enqueue else {}
                return {**summary, **delivery}
        stage = "receive"
        with gmail_service() as service:
            return run(Gmail(service), account=account, query=query, limit=limit,
                       max_pages=max_pages, stop_words=stop_words)
    except Exception as error:
        details = error_summary(error)
        report("receiver_failed", stage=stage, **details)
        return {"status": "failed", "stage": stage, **details}


def handler(event, context):
    if isinstance(event, dict) and "mode" in event:
        if event == {"mode": "check_ocr_queue"}:
            result = {"status": "ok", **ocr_queue.queue_diagnostics()}
        elif event == {"mode": "test_ocr_queue"}:
            try:
                ocr_queue.send_probe()
                result = {"status": "ok", "probe": "ocr-v1", "ocr_queued": 1}
            except ReceiverError as exc:
                result = {"status": "failed", "ocr_queued": 0, "ocr_queue_error": str(exc)}
        else:
            result = {"status": "failed", "detail": "invalid_mode"}
    else:
        result = execute(context)
    return {
        "statusCode": 200 if result["status"] == "ok" else 502,
        "headers": {"Content-Type": "application/json"},
        "isBase64Encoded": False,
        "body": json.dumps(result, ensure_ascii=False),
    }


def main():
    return int(execute()["status"] != "ok")


if __name__ == "__main__":
    sys.exit(main())
