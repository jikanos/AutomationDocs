"""Send verified source IDs to Yandex Message Queue after the StoreDoc commit."""

import json
import os
import re
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
from urllib.parse import urlencode
from xml.etree import ElementTree

from .diagnostics import ReceiverError, report

HOST = "message-queue.api.cloud.yandex.net"
ENDPOINT = f"https://{HOST}/"
STANDARD_QUEUE = re.compile(re.escape(ENDPOINT) + r"[a-z0-9]+/[a-z0-9]+/([A-Za-z0-9_-]{1,80})")
URL = "RECEIVER_OCR_QUEUE_URL"
ACCESS_ID = "RECEIVER_YMQ_ACCESS_KEY_ID"
SECRET = "RECEIVER_YMQ_SECRET_ACCESS_KEY"
FORMATS = {"application/pdf", "image/jpeg", "image/png"}
MAX_SIZE = 10_000_000
MAX_BATCH = 20
START_WINDOW = 10
RETRY_DELAY = timedelta(seconds=60)


def eligible(file):
    size = file.get("size_bytes")
    return file.get("mime_type") in FORMATS and type(size) is int and 0 < size <= MAX_SIZE


def enabled():
    return bool(os.environ.get(URL, "").strip())


def queue_diagnostics():
    """Only inspect the local environment. Never return the URL or key values."""
    missing = [k for k in (URL, ACCESS_ID, SECRET) if not os.environ.get(k, "").strip()]
    match = STANDARD_QUEUE.fullmatch(os.environ.get(URL, ""))
    name = match[1] if match else None
    valid = bool(name and name.lower() != "document-analyzer" and not name.lower().endswith("-dlq"))
    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials
        signer = all((SigV4Auth, AWSRequest, Credentials))
    except ImportError:
        signer = False
    return {
        "enabled": enabled(), "queue_configured": valid and signer and not missing,
        "queue_name": name, "missing": missing, "url_valid": valid, "signer_available": signer,
    }


def _send(payload):
    if not queue_diagnostics()["queue_configured"]:
        raise ReceiverError("invalid_ocr_queue_config")
    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials

        body = urlencode({
            "Action": "SendMessage", "Version": "2012-11-05", "QueueUrl": os.environ[URL],
            "MessageBody": json.dumps(payload, separators=(",", ":")),
        }).encode("ascii")
        request = AWSRequest(method="POST", url=ENDPOINT, data=body,
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
        signer = SigV4Auth(Credentials(os.environ[ACCESS_ID], os.environ[SECRET]), "sqs", "ru-central1")
        signer.add_auth(request)
        # Send only to the signed endpoint. Never follow redirects with credentials.
        with closing(HTTPSConnection(HOST, timeout=5)) as client:
            client.request("POST", "/", body=body, headers=dict(request.headers.items()))
            response = client.getresponse()
            status = response.status
            data = response.read(65536) if status == 200 else b""
    except Exception:
        raise ReceiverError("ocr_queue_send_failed") from None
    if status != 200:
        raise ReceiverError(f"ocr_queue_http_{status}")
    try:
        message_id = ElementTree.fromstring(data).findtext("./{*}SendMessageResult/{*}MessageId")
    except (ElementTree.ParseError, LookupError, ValueError):
        raise ReceiverError("invalid_ocr_queue_response") from None
    if not message_id or not message_id.strip():
        raise ReceiverError("unconfirmed_ocr_delivery")


def send_source(source_id):
    if type(source_id) is not int or not 0 < source_id < 2**63:
        raise ReceiverError("invalid_ocr_source")
    _send({"source_id": source_id})


def send_probe():
    _send({"probe": "ocr-v1"})


def flush_outbox(collection):
    """Claim a bounded batch. Unconfirmed jobs become available on a later Gmail run."""
    stats = {"ocr_queued": 0, "ocr_queue_failed": 0, "ocr_pending": None}
    deadline = time.monotonic() + START_WINDOW
    try:
        if not queue_diagnostics()["queue_configured"]:
            stats.update(ocr_queue_failed=1, ocr_queue_error="invalid_ocr_queue_config")
        else:
            for _ in range(MAX_BATCH):
                if time.monotonic() >= deadline:
                    break
                now = datetime.now(timezone.utc)
                # Claim separately from delivery, so concurrent receivers take different jobs.
                job = collection.find_one_and_update(
                    {"available_at": {"$lte": now}},
                    {"$set": {"available_at": now + RETRY_DELAY}},
                    sort=[("available_at", 1), ("_id", 1)], projection={"_id": 1},
                )
                if job is None:
                    break
                try:
                    send_source(job["_id"])
                except ReceiverError as exc:
                    stats["ocr_queue_failed"] += 1
                    stats["ocr_queue_error"] = str(exc)
                    continue
                # A crash between SendMessage and deletion can duplicate the same source ID.
                stats["ocr_queued"] += 1
                collection.delete_one({"_id": job["_id"]})
        stats["ocr_pending"] = collection.count_documents({})
    except Exception:
        # A committed receipt must not be reported as a failed Gmail import.
        stats["ocr_queue_failed"] += 1
        stats["ocr_queue_error"] = "ocr_outbox_failed"
    report("ocr_outbox_complete", **stats)
    return stats
