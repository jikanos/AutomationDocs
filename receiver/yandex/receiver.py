"""Receive Gmail originals into Object Storage and register them in StoreDoc."""
import base64
import hashlib
import json
import mimetypes
import os
import re
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses
from http.client import HTTPSConnection
from io import BytesIO
from itertools import islice
from pathlib import Path
from urllib.parse import quote, urlencode

IMAGE_MIN_SIDE = 200
STOP_WORD_HEADERS = ("Subject", "From", "To", "Cc", "Reply-To", "Bcc")

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


class ReceiverError(Exception):
    """Known failure whose short description is safe to log."""


def report(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def decode_data(data):
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def content_id_of(part):
    return next(
        (header["value"] for header in part.get("headers", ())
         if header["name"].casefold() == "content-id"),
        "",
    )


def mime_parts(part):
    if part.get("filename") or not part.get("parts"):
        yield part
        return
    for child in part["parts"]:
        yield from mime_parts(child)


def raw_file_parts(message):
    for part in message.iter_parts() if message.is_multipart() else ():
        if part.get_filename():
            if not part.is_multipart():
                yield part
        elif part.get_content_maintype() == "multipart":
            yield from raw_file_parts(part)
    if message.get_filename() and not message.is_multipart():
        yield message


def pick_raw_part(message, filename, content_id, size):
    matches = [
        data for part in raw_file_parts(message)
        if part.get_filename() == filename
        and (not content_id or part.get("Content-ID", "") == content_id)
        and (data := part.get_payload(decode=True)) is not None
        and len(data) == size
    ]
    if len(matches) != 1:
        raise ReceiverError("cannot identify the original attachment in raw MIME")
    return matches[0]


@dataclass(frozen=True)
class Attachment:
    name: str
    mime_type: str
    data: bytes

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest()


class Gmail:
    def __init__(self, service):
        self.users = service.users()
        self.api = self.users.messages()

    def account(self):
        return self.users.getProfile(userId="me").execute()["emailAddress"]

    def message_pages(self, query, page_size):
        token = None
        while True:
            page = self.api.list(
                userId="me", q=query, maxResults=page_size, pageToken=token
            ).execute()
            token = page.get("nextPageToken")
            yield [row["id"] for row in page.get("messages", [])], bool(token)
            if not token:
                return

    def raw(self, message_id):
        encoded = self.api.get(userId="me", id=message_id, format="raw").execute()["raw"]
        return BytesParser(policy=policy.default).parsebytes(decode_data(encoded))

    def download_attachment(self, message_id, part, raw=None):
        body = part.get("body", {})
        size = body.get("size")
        if type(size) is not int or size < 0:
            raise ReceiverError("Gmail attachment size is missing")
        from googleapiclient.errors import HttpError
        data = None
        if body.get("attachmentId"):
            try:
                payload = self.api.attachments().get(
                    userId="me", messageId=message_id, id=body["attachmentId"]
                ).execute()
            except HttpError as error:
                if error.resp.status not in (403, 404, 410):
                    raise
            else:
                if payload.get("data") is not None:
                    data = decode_data(payload["data"])
        elif body.get("data") is not None:
            data = decode_data(body["data"])
        if data is None:
            data = pick_raw_part(
                raw if raw is not None else self.raw(message_id),
                part["filename"], content_id_of(part), size,
            )
        if len(data) != size:
            raise ReceiverError("Gmail attachment size mismatch")
        mime = part.get("mimeType") or "application/octet-stream"
        if mime == "application/octet-stream":
            mime = mimetypes.guess_type(part["filename"])[0] or mime
        return Attachment(part["filename"], mime, data)

    def message(self, message_id):
        return self.api.get(userId="me", id=message_id, format="full").execute()

    def filtered_body(self, message_id, payload):
        candidates = sorted(text_parts(payload), key=lambda part: part.get("mimeType") != "text/plain")
        if not candidates:
            return ""
        part = candidates[0]
        body = part.get("body", {})
        data = body.get("data")
        if data is None and body.get("attachmentId"):
            data = self.api.attachments().get(
                userId="me", messageId=message_id, id=body["attachmentId"]
            ).execute().get("data")
        charset = gmail_headers(part).get_content_charset() or "utf-8"
        try:
            return decode_data(data or "").decode(charset, errors="replace")
        except LookupError:
            return decode_data(data or "").decode("utf-8", errors="replace")

    def receipt(self, message_id, message, headers, body):
        return {
            "origin": "gmail",
            "message_id": message_id,
            "subject": str(headers.get("Subject", "")),
            "from": str(headers.get("From", "")),
            "to": [address for _, address in getaddresses(headers.get_all("To", [])) if address],
            "cc": [address for _, address in getaddresses(headers.get_all("Cc", [])) if address],
            "body": body,
            "received_at": datetime.fromtimestamp(int(message["internalDate"]) / 1000, timezone.utc),
        }


def gmail_headers(part):
    headers = EmailMessage(policy=policy.default)
    for header in part.get("headers", ()):
        headers.set_raw(header["name"], header["value"])
    return headers


def text_parts(part):
    mime_type = part.get("mimeType", "")
    if part.get("filename") or gmail_headers(part).get_content_disposition() == "attachment":
        return
    if mime_type in ("text/plain", "text/html"):
        yield part
    elif mime_type.startswith("multipart/"):
        for child in part.get("parts", ()):
            yield from text_parts(child)


def stop_word_field(message_headers, stop_words):
    for field in STOP_WORD_HEADERS:
        headers = message_headers.get_all(field, [])
        if not headers:
            continue
        addresses = (
            {address.casefold() for _, address in getaddresses(headers)}
            if field != "Subject" else set()
        )
        for word in stop_words:
            if re.fullmatch(r"[^@\s]+@[^@\s]+", word):
                if word in addresses:
                    return field
                continue
            pattern = rf"(?<!\w){re.escape(word)}(?!\w)"
            if any(re.search(pattern, " ".join(str(header).casefold().split())) for header in headers):
                return field
    return None


def image_dimensions(data):
    from PIL import Image

    try:
        with Image.open(BytesIO(data)) as image:
            return image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


STORAGE_HOST = "storage.yandexcloud.net"


def storage_key(message_id, index, filename):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", message_id):
        raise ReceiverError("unexpected Gmail message ID")
    name = re.sub(r"[/\\\x00-\x1f\x7f]", "_", filename)
    return f"gmail/{message_id}/{index:04d}-{name}"


class ObjectStorage:
    def __init__(self, bucket, iam_token):
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
            raise ReceiverError("invalid Object Storage bucket name")
        if not iam_token:
            raise ReceiverError("missing IAM token from the Cloud Functions service account")
        self.bucket = bucket
        self.iam_token = iam_token

    def request_headers(self):
        return {"Authorization": f"Bearer {self.iam_token}", "Date": formatdate(usegmt=True)}

    def store_and_verify(self, key, attachment, source_sha256):
        if len(key.encode("utf-8")) > 1024:
            raise ReceiverError("Object Storage key exceeds 1024 bytes")
        path = "/" + self.bucket + "/" + quote(key, safe="/")
        headers = self.request_headers()
        headers.update({
            "Content-Type": attachment.mime_type,
            "If-None-Match": "*",
            "Content-MD5": base64.b64encode(
                hashlib.md5(attachment.data, usedforsecurity=False).digest()
            ).decode("ascii"),
        })
        with closing(HTTPSConnection(STORAGE_HOST, timeout=25)) as connection:
            connection.request("PUT", path, body=attachment.data, headers=headers)
            with connection.getresponse() as response:
                if response.status not in (200, 412):
                    raise ReceiverError(f"Object Storage PUT returned HTTP {response.status}")
                reused = response.status == 412
                version_id = None if reused else response.getheader("X-Amz-Version-Id")
        if version_id and version_id != "null":
            path += "?" + urlencode({"versionId": version_id})

        checksum = hashlib.sha256()
        size = 0
        with closing(HTTPSConnection(STORAGE_HOST, timeout=25)) as connection:
            connection.request("GET", path, headers=self.request_headers())
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ReceiverError(f"Object Storage GET returned HTTP {response.status}")
                version_id = response.getheader("X-Amz-Version-Id") or version_id
                while chunk := response.read(128 * 1024):
                    size += len(chunk)
                    if size > len(attachment.data):
                        raise ReceiverError("Object Storage object size does not match Gmail")
                    checksum.update(chunk)
        saved_sha256 = checksum.hexdigest()
        if size != len(attachment.data):
            raise ReceiverError("Object Storage object size does not match Gmail")
        if saved_sha256 != source_sha256:
            raise ReceiverError("Object Storage SHA-256 does not match Gmail")
        return {"sha256_saved": saved_sha256, "reused": reused, "version_id": version_id}


class StoreDoc:
    def __init__(self, client, database):
        from pymongo.write_concern import WriteConcern

        self.client = client
        db = client.get_database(database, write_concern=WriteConcern("majority"))
        self.receipts = db["receipts"]
        self.sources = db["sources"]
        self.counters = db["counters"]

    def prepare(self):
        if not self.client.admin.command("hello").get("setName"):
            raise ReceiverError("StoreDoc must be an unsharded replica set")
        self.receipts.create_index(
            [("origin", 1), ("message_id", 1)], name="origin_message_id", unique=True,
            partialFilterExpression={"message_id": {"$type": "string"}},
        )
        self.sources.create_index("receipt_id")
        self.sources.create_index("file.sha256")
        for collection in ("receipts", "sources"):
            self.counters.update_one(
                {"_id": collection}, {"$setOnInsert": {"sequence": 0}}, upsert=True
            )

    def processed(self, message_ids):
        cursor = self.receipts.find(
            {"origin": "gmail", "message_id": {"$in": message_ids}},
            {"_id": 0, "message_id": 1},
        )
        return {row["message_id"] for row in cursor}

    def register(self, receipt, files):
        from pymongo import ReturnDocument, timeout
        from pymongo.errors import DuplicateKeyError
        from pymongo.read_concern import ReadConcern
        from pymongo.write_concern import WriteConcern

        match = {"origin": receipt["origin"], "message_id": receipt["message_id"]}

        def write(session):
            if self.receipts.find_one(match, {"_id": 1}, session=session):
                return False
            receipt_id = self.counters.find_one_and_update(
                {"_id": "receipts"}, {"$inc": {"sequence": 1}},
                return_document=ReturnDocument.AFTER, session=session,
            )["sequence"]
            self.receipts.insert_one(
                dict(receipt, _id=receipt_id, processed_at=datetime.now(timezone.utc)),
                session=session,
            )
            if files:
                last_source_id = self.counters.find_one_and_update(
                    {"_id": "sources"}, {"$inc": {"sequence": len(files)}},
                    return_document=ReturnDocument.AFTER, session=session,
                )["sequence"]
                self.sources.insert_many(
                    [
                        {"_id": source_id, "receipt_id": receipt_id, "file": file}
                        for source_id, file in enumerate(files, last_source_id - len(files) + 1)
                    ],
                    session=session,
                )
            return True

        try:
            with timeout(15), self.client.start_session() as session:
                return session.with_transaction(
                    write, read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority")
                )
        except DuplicateKeyError:
            if self.receipts.find_one(match, {"_id": 1}):
                return False
            raise


def error_summary(error):
    from google.auth.exceptions import RefreshError
    from googleapiclient.errors import HttpError

    details = {"error_type": type(error).__name__}
    if isinstance(error, HttpError):
        details["http_status"] = error.resp.status
    elif isinstance(error, RefreshError):
        known_codes = {
            "access_denied", "admin_policy_enforced", "deleted_client", "invalid_client",
            "invalid_grant", "invalid_request", "invalid_scope", "org_internal",
            "rate_limit_exceeded", "server_error", "temporarily_unavailable", "unauthorized_client",
        }
        code = next((arg.get("error") for arg in error.args if isinstance(arg, dict)), None)
        if code is None and error.args and isinstance(error.args[0], str):
            code = error.args[0].partition(":")[0].strip()
        details["oauth_error"] = code if isinstance(code, str) and code in known_codes else "unknown"
    elif isinstance(error, ReceiverError):
        details["detail"] = str(error)
    elif type(getattr(error, "code", None)) is int:
        details["error_code"] = error.code
    return details


def read_files(gmail, message_id, parts, raw, storage, summary):
    files = []
    failed = False
    for index, part in enumerate(parts, start=1):
        try:
            attachment = gmail.download_attachment(message_id, part, raw)
        except Exception as error:
            failed = True
            summary["files_failed"] += 1
            report("gmail_attachment_failed", message_id=message_id, filename=part["filename"],
                   **error_summary(error))
            continue
        summary["files_read"] += 1
        if attachment.mime_type.casefold().startswith("image/"):
            size_px = image_dimensions(attachment.data)
            if size_px is None:
                report("gmail_image_dimensions_unknown", message_id=message_id, filename=attachment.name)
            elif min(size_px) < IMAGE_MIN_SIDE:
                summary["files_filtered"] += 1
                report("gmail_small_image_skipped", message_id=message_id, filename=attachment.name,
                       width=size_px[0], height=size_px[1])
                continue
        source_sha256 = attachment.sha256
        size = len(attachment.data)
        report("gmail_attachment_read", message_id=message_id, filename=attachment.name,
               mime_type=attachment.mime_type, size_bytes=size, sha256=source_sha256)
        if storage is None:
            continue
        key = None
        try:
            key = storage_key(message_id, index, attachment.name)
            verified = storage.store_and_verify(key, attachment, source_sha256)
        except Exception as error:
            failed = True
            summary["storage_failures"] += 1
            report("storage_attachment_failed", message_id=message_id, object_key=key,
                   filename=attachment.name, **error_summary(error))
            continue
        summary["files_verified"] += 1
        report("storage_attachment_verified", message_id=message_id, bucket=storage.bucket,
               object_key=key, size_bytes=size, sha256_source=source_sha256, **verified)
        file = {
            "filename": attachment.name, "mime_type": attachment.mime_type, "size_bytes": size,
            "sha256": source_sha256, "bucket": storage.bucket, "object_key": key,
        }
        if verified["version_id"] and verified["version_id"] != "null":
            file["version_id"] = verified["version_id"]
        files.append(file)
    return files, failed


def run(gmail, *, account, query, limit, storage=None, database=None, max_pages=10, stop_words=()):
    if gmail.account().casefold() != account:
        raise ReceiverError("connected Gmail account does not match the configured account")
    if database is not None and storage is None:
        raise ReceiverError("StoreDoc requires an Object Storage bucket")
    summary = {
        "messages_matched": 0, "messages_skipped": 0, "messages_failed": 0,
        "messages_filtered": 0, "files_read": 0, "files_failed": 0, "files_filtered": 0,
        "storage_enabled": storage is not None,
        "files_verified": 0, "storage_failures": 0, "storedoc_enabled": database is not None,
        "receipts_written": 0, "sources_written": 0, "database_failures": 0,
        "scan_truncated": False,
    }
    remaining = limit
    pages = gmail.message_pages(query, 100 if database is not None else min(limit, 100))
    for ids, has_more in islice(pages, max_pages):
        summary["scan_truncated"] = has_more
        try:
            processed = database.processed(ids) if database is not None and ids else set()
        except Exception as error:
            summary["database_failures"] += 1
            report("storedoc_lookup_failed", **error_summary(error))
            break
        for message_id in ids:
            summary["messages_matched"] += 1
            if message_id in processed:
                summary["messages_skipped"] += 1
                continue
            remaining -= 1
            receive_message(gmail, message_id, storage, database, summary, stop_words)
            if remaining == 0:
                break
        if remaining == 0:
            break
    summary["scan_truncated"] = (
        remaining > 0 and not summary["database_failures"] and summary["scan_truncated"]
    )
    summary["status"] = "failed" if any(summary[name] for name in (
        "messages_failed", "files_failed", "storage_failures", "database_failures"
    )) else "ok"
    report("receiver_complete", **summary)
    return summary


def receive_message(gmail, message_id, storage, database, summary, stop_words):
    try:
        message = gmail.message(message_id)
        parts = [part for part in mime_parts(message["payload"]) if part.get("filename")]
        headers = gmail_headers(message["payload"]) if stop_words else None
        filtered_field = stop_word_field(headers, stop_words) if stop_words else None
        raw = receipt = None
        if database is not None:
            if filtered_field:
                body = gmail.filtered_body(message_id, message["payload"])
                receipt = gmail.receipt(message_id, message, headers, body)
            else:
                raw = gmail.raw(message_id)
                part = raw.get_body(preferencelist=("plain", "html"))
                body = part.get_content() if part is not None else ""
                receipt = gmail.receipt(message_id, message, raw, body)
    except Exception as error:
        summary["messages_failed"] += 1
        report("gmail_message_failed", message_id=message_id, **error_summary(error))
        return
    report("gmail_message_read", message_id=message_id, attachment_count=len(parts))
    if filtered_field:
        summary["messages_filtered"] += 1
        report("gmail_message_filtered", message_id=message_id, field=filtered_field)
        files, failed = [], False
    else:
        files, failed = read_files(gmail, message_id, parts, raw, storage, summary)
    if database is None or failed:
        return
    try:
        registered = database.register(receipt, files)
    except Exception as error:
        summary["database_failures"] += 1
        report("storedoc_register_failed", message_id=message_id, **error_summary(error))
        return
    if registered:
        summary["receipts_written"] += 1
        summary["sources_written"] += len(files)
        report("storedoc_receipt_registered", message_id=message_id, sources=len(files))
    else:
        summary["messages_skipped"] += 1


def gmail_service():
    import google_auth_httplib2
    import httplib2
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    fields = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
    config = {name: os.environ.get(name, "").strip() for name in fields}
    missing = [name for name in fields if config[name] in ("", "null")]
    if missing:
        raise ReceiverError("missing OAuth settings: " + ", ".join(missing))
    credentials = Credentials(
        token=None, refresh_token=config["GMAIL_REFRESH_TOKEN"],
        client_id=config["GOOGLE_CLIENT_ID"], client_secret=config["GOOGLE_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token", scopes=[GMAIL_SCOPE],
    )
    http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=25))
    return build("gmail", "v1", http=http, cache_discovery=False)


def storedoc_client():
    from pymongo import MongoClient

    hosts = [host.strip() for host in os.environ["RECEIVER_STOREDOC_HOSTS"].split(",")]
    if not all(re.fullmatch(r"[a-z0-9.-]+:27018", host) for host in hosts):
        raise ReceiverError("use StoreDoc host FQDNs with port 27018")
    return MongoClient(
        hosts, username=os.environ["RECEIVER_STOREDOC_USER"],
        password=os.environ["RECEIVER_STOREDOC_PASSWORD"],
        authSource=os.environ["RECEIVER_STOREDOC_DATABASE"],
        tls=True, tlsCAFile=str(Path(__file__).with_name("RootCA.pem")),
        serverSelectionTimeoutMS=5000, timeoutMS=10000, maxPoolSize=4,
    )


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
        token = (getattr(context, "token", None) or {}).get("access_token") if bucket else None
        storage = ObjectStorage(bucket, token) if bucket else None
        max_pages = int(os.environ.get("RECEIVER_MAX_PAGES", "10"))
        if not 1 <= max_pages <= 50:
            raise ReceiverError("Gmail scan page limit must be between 1 and 50")
        fields = ("HOSTS", "DATABASE", "USER", "PASSWORD")
        configured = [
            os.environ.get(f"RECEIVER_STOREDOC_{field}", "").strip() not in ("", "null")
            for field in fields
        ]
        if any(configured) and (not all(configured) or storage is None):
            raise ReceiverError("StoreDoc requires hosts, database, user, password and Object Storage")
        if all(configured):
            stage = "storedoc"
            with storedoc_client() as client:
                database = StoreDoc(client, os.environ["RECEIVER_STOREDOC_DATABASE"])
                database.prepare()
                stage = "receive"
                with gmail_service() as service:
                    return run(Gmail(service), account=account, query=query, limit=limit,
                               storage=storage, database=database, max_pages=max_pages,
                               stop_words=stop_words)
        stage = "receive"
        with gmail_service() as service:
            return run(Gmail(service), account=account, query=query, limit=limit,
                       storage=storage, max_pages=max_pages, stop_words=stop_words)
    except Exception as error:
        details = error_summary(error)
        report("receiver_failed", stage=stage, **details)
        return {"status": "failed", "stage": stage, **details}


def handler(event, context):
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
