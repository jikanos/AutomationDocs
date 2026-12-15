"""Send one committed OCR result using the Yandex Message Queue Query API."""

import json
import os
import re
from contextlib import closing
from http.client import HTTPSConnection
from urllib.parse import urlencode
from xml.etree import ElementTree

HOST = "message-queue.api.cloud.yandex.net"
ENDPOINT = f"https://{HOST}/"
QUEUE_URL = re.compile(re.escape(ENDPOINT) + r"[a-z0-9]+/[a-z0-9]+/[A-Za-z0-9_-]{1,80}")


def queue_diagnostics():
    """Inspect local settings only. Do not return credentials or attempt a delivery."""
    url = os.environ.get("OCR_ANALYZER_QUEUE_URL", "")
    missing = [key for key in ("OCR_ANALYZER_QUEUE_URL", "OCR_YMQ_ACCESS_KEY_ID",
                               "OCR_YMQ_SECRET_ACCESS_KEY") if not os.environ.get(key, "").strip()]
    valid_url = bool(QUEUE_URL.fullmatch(url))
    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials
        signer = all((SigV4Auth, AWSRequest, Credentials))
    except ImportError:
        signer = False
    return {
        "queue_configured": valid_url and not missing and signer,
        "queue_name": url.rsplit("/", 1)[-1] if valid_url else None,
        "missing": missing, "url_valid": valid_url, "signer_available": signer,
    }


def _signed_headers(body, access_id, secret):
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    request = AWSRequest(method="POST", url=ENDPOINT, data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
    SigV4Auth(Credentials(access_id, secret), "sqs", "ru-central1").add_auth(request)
    return dict(request.headers.items())


def send_event(source_id, event_id) -> None:
    if type(source_id) is not int or not 0 < source_id < 2**63:
        raise ValueError("Invalid source ID")
    if not isinstance(event_id, str) or not re.fullmatch(r"[a-fA-F0-9]{24}", event_id):
        raise ValueError("Invalid event ID")

    url = os.environ.get("OCR_ANALYZER_QUEUE_URL", "")
    if not QUEUE_URL.fullmatch(url):
        raise ValueError("Invalid standard queue URL")
    access_id = os.environ.get("OCR_YMQ_ACCESS_KEY_ID", "")
    secret = os.environ.get("OCR_YMQ_SECRET_ACCESS_KEY", "")
    if not access_id.strip() or not secret.strip():
        raise ValueError("Missing YMQ credentials")

    body = urlencode({
        "Action": "SendMessage", "Version": "2012-11-05", "QueueUrl": url,
        "MessageBody": json.dumps({"source_id": source_id, "event_id": event_id}, separators=(",", ":")),
    }).encode("ascii")
    try:
        # Send only to the signed endpoint. HTTPSConnection never follows redirects or retries.
        headers = _signed_headers(body, access_id, secret)
        with closing(HTTPSConnection(HOST, timeout=5)) as client:
            client.request("POST", "/", body=body, headers=headers)
            response = client.getresponse()
            status = response.status
            data = response.read(65536) if status == 200 else b""
    except Exception:
        # Never include credentials, headers, or the raw service response in errors.
        raise RuntimeError("YMQ SendMessage failed") from None
    if status != 200:
        raise RuntimeError(f"YMQ SendMessage HTTP {status}")
    try:
        message_id = ElementTree.fromstring(data).findtext("./{*}SendMessageResult/{*}MessageId")
    except (ElementTree.ParseError, LookupError, ValueError):
        raise RuntimeError("Invalid YMQ response") from None
    if not message_id or not message_id.strip():
        raise RuntimeError("YMQ did not confirm delivery")
