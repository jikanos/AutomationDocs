"""Receive Gmail originals into Google Drive and MongoDB."""
import argparse
import base64
import hashlib
import io
import json
import mimetypes
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from uuid import uuid4

FOLDER = "application/vnd.google-apps.folder"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
RECEIPT_INDEX = "receipt_gmail_message_id_unique"
HEADER_FIELDS = ("Subject", "From", "To", "Cc", "Reply-To", "Bcc")
LEASE_SECONDS = 660


class ReceiverError(Exception):
    """Known failure whose short description is safe to log."""


class Busy(ReceiverError):
    pass


def report(event, **fields):
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def decode_data(data):
    return base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)


def headers_of(part):
    values = {}
    for header in part.get("headers", ()):
        values.setdefault(header["name"].casefold(), []).append(header["value"])
    return values


def first(headers, name):
    return next(iter(headers.get(name.casefold(), ())), "")


def recipients(headers, name):
    return [address for _, address in getaddresses(headers.get(name.casefold(), [])) if address]


def stopped(headers, terms):
    for name in HEADER_FIELDS:
        values = headers.get(name.casefold(), [])
        addresses = set(address.casefold() for address in recipients(headers, name))
        for term in terms:
            if "@" in term and not any(char.isspace() for char in term):
                if term in addresses:
                    return name
            elif any(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", value.casefold()) for value in values):
                return name
    return None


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

    def message_ids(self, query, max_pages, deadline):
        token = None
        for _ in range(max_pages):
            if time.monotonic() >= deadline:
                return
            page = self.api.list(userId="me", q=query, maxResults=100, pageToken=token).execute()
            yield from (row["id"] for row in page.get("messages", []))
            token = page.get("nextPageToken")
            if not token:
                return

    def _raw(self, message_id):
        encoded = self.api.get(userId="me", id=message_id, format="raw").execute()["raw"]
        return BytesParser(policy=policy.default).parsebytes(decode_data(encoded))

    def _attachment(self, message_id, part):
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
                self._raw(message_id), part["filename"], first(headers_of(part), "Content-ID"), size
            )
        if len(data) != size:
            raise ReceiverError("Gmail attachment size mismatch")
        mime = part.get("mimeType") or "application/octet-stream"
        if mime == "application/octet-stream":
            mime = mimetypes.guess_type(part["filename"])[0] or mime
        return Attachment(part["filename"], mime, data)

    def prepare(self, message_id, stop_words):
        from PIL import Image, UnidentifiedImageError
        full = self.api.get(userId="me", id=message_id, format="full").execute()
        payload = full["payload"]
        headers = headers_of(payload)
        excluded = stopped(headers, stop_words)
        if excluded:
            report("stop_word", message_id=message_id, field=excluded)
            files = []
        else:
            files = []
            for part in mime_parts(payload):
                if not part.get("filename"):
                    continue
                attachment = self._attachment(message_id, part)
                if attachment.mime_type.startswith("image/"):
                    try:
                        with Image.open(io.BytesIO(attachment.data)) as image:
                            width, height = image.size
                    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
                        report("image_size_unknown", message_id=message_id, filename=attachment.name)
                    else:
                        if width < 200 or height < 200:
                            report("small_image", message_id=message_id, filename=attachment.name,
                                   width=width, height=height)
                            continue
                files.append(attachment)

        body = self._raw(message_id).get_body(preferencelist=("plain", "html"))
        receipt = {
            "origin": "gmail",
            "message_id": message_id,
            "subject": first(headers, "Subject"),
            "from": first(headers, "From"),
            "to": recipients(headers, "To"),
            "cc": recipients(headers, "Cc"),
            "body": body.get_content() if body is not None else "",
            "received_at": datetime.fromtimestamp(int(full["internalDate"]) / 1000, tz=timezone.utc),
        }
        return receipt, files


def drive_literal(value):
    return value.replace("\\", "\\\\").replace("'", "\\'")


class Drive:
    def __init__(self, service, root_id):
        self.api = service.files()
        self.root_id = root_id
        self.drive_id = None

    def metadata(self, file_id, fields):
        return self.api.get(fileId=file_id, fields=fields, supportsAllDrives=True).execute()

    def check_root(self, writing):
        root = self.metadata(self.root_id, "mimeType,trashed,driveId,capabilities(canAddChildren)")
        if root.get("mimeType") != FOLDER or root.get("trashed") or (
            writing and not root.get("capabilities", {}).get("canAddChildren")
        ):
            raise ReceiverError("Drive root is unavailable or not writable")
        self.drive_id = root.get("driveId")

    def _folder(self, name, parent, reuse=False):
        query = (
            f"'{drive_literal(parent)}' in parents and name = '{drive_literal(name)}' "
            f"and mimeType = '{FOLDER}' and trashed = false"
        )
        corpus = {"corpora": "drive", "driveId": self.drive_id} if self.drive_id else {}
        result = self.api.list(q=query, fields="nextPageToken,files(id)", pageSize=2,
                               supportsAllDrives=True, includeItemsFromAllDrives=True, **corpus).execute()
        matches = result.get("files", [])
        if result.get("nextPageToken") or len(matches) > 1 or (matches and not reuse):
            raise ReceiverError("ambiguous shard or material folder already exists")
        if matches:
            return matches[0]["id"]
        return self.api.create(body={"name": name, "mimeType": FOLDER, "parents": [parent]},
                               fields="id", supportsAllDrives=True).execute()["id"]

    def store(self, source_id, attachment):
        from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload
        shard = self._folder(f"{(source_id - 1) // 1000:03d}", self.root_id, reuse=True)
        folder = self._folder(str(source_id), shard)
        media = MediaIoBaseUpload(io.BytesIO(attachment.data), mimetype=attachment.mime_type)
        uploaded = self.api.create(body={"name": attachment.name, "parents": [folder]},
                                   media_body=media, fields="id", supportsAllDrives=True).execute()
        file_id = uploaded["id"]
        meta = self.metadata(file_id, "name,size,parents,sha256Checksum,webViewLink")
        original_hash = attachment.sha256
        if (meta.get("name") != attachment.name or int(meta.get("size", -1)) != len(attachment.data)
                or meta.get("parents") != [folder]):
            raise ReceiverError("saved Drive metadata does not match Gmail attachment")
        saved_hash = meta.get("sha256Checksum")
        if not saved_hash:
            sink = io.BytesIO()
            download = MediaIoBaseDownload(sink, self.api.get_media(fileId=file_id, supportsAllDrives=True))
            done = False
            while not done:
                _, done = download.next_chunk()
            saved_bytes = sink.getbuffer()
            if len(saved_bytes) != len(attachment.data):
                raise ReceiverError("saved Drive size mismatch")
            saved_hash = hashlib.sha256(saved_bytes).hexdigest()
        if saved_hash.casefold() != original_hash:
            raise ReceiverError("saved Drive SHA-256 mismatch")
        return original_hash, meta.get("webViewLink") or f"https://drive.google.com/open?id={file_id}"


class Registry:
    def __init__(self, db):
        self.db = db

    def check(self, writing):
        self.db.command("ping")
        for counter in ("receipts", "sources"):
            row = self.db.counters.find_one({"_id": counter}, {"sequence": 1})
            if row is None or not isinstance(row.get("sequence"), int) or row["sequence"] < 0:
                raise ReceiverError(f"missing or invalid counter {counter}")
        index = self.db.receipts.index_information().get(RECEIPT_INDEX, {})
        if writing and (not index.get("unique") or index.get("key") != [("message_id", 1)]
                        or index.get("partialFilterExpression") != {"message_id": {"$type": "string"}}):
            raise ReceiverError("required unique Gmail receipt index is missing or invalid")

    def seen(self, message_id):
        return self.db.receipts.find_one({"message_id": message_id}, {"_id": 1}) is not None

    def lock(self, account, owner):
        from pymongo.errors import DuplicateKeyError
        now = datetime.now(timezone.utc)
        try:
            self.db.receiver_locks.update_one(
                {"_id": account, "until": {"$lte": now}},
                {"$set": {"owner": owner, "until": now + timedelta(seconds=LEASE_SECONDS)}},
                upsert=True,
            )
        except DuplicateKeyError as error:
            raise Busy("another Receiver invocation holds the account lease") from error

    def unlock(self, account, owner):
        self.db.receiver_locks.delete_one({"_id": account, "owner": owner})

    def reserve(self, name):
        from pymongo import ReturnDocument
        row = self.db.counters.find_one_and_update(
            {"_id": name}, {"$inc": {"sequence": 1}}, return_document=ReturnDocument.AFTER,
        )
        if row is None:
            raise ReceiverError(f"counter {name} disappeared")
        return row["sequence"]

    def publish(self, receipt, attachments, drive):
        if self.seen(receipt["message_id"]):
            return
        receipt_id = self.reserve("receipts")
        results = []
        for attachment in attachments:
            source_id = self.reserve("sources")
            self.db.sources.insert_one({"_id": source_id, "receipt_id": receipt_id})
            sha256, link = drive.store(source_id, attachment)
            result = {
                "relative_path": f"{(source_id - 1) // 1000:03d}/{source_id}/",
                "files": [{"filename": attachment.name, "mime_type": attachment.mime_type,
                           "size_bytes": len(attachment.data), "sha256": sha256}],
            }
            if self.db.sources.update_one(
                {"_id": source_id, "receipt_id": receipt_id}, {"$set": {"receipt_result": result}}
            ).matched_count != 1:
                raise ReceiverError("source update could not be verified")
            results.append((source_id, result, link))
        for source_id, result, _ in results:
            source = self.db.sources.find_one({"_id": source_id})
            if not source or source.get("receipt_id") != receipt_id or source.get("receipt_result") != result:
                raise ReceiverError("source readback mismatch")
        self.db.receipts.insert_one(dict(receipt, _id=receipt_id, processed_at=datetime.now(timezone.utc)))
        if not self.db.receipts.find_one({"_id": receipt_id, "message_id": receipt["message_id"]}):
            raise ReceiverError("receipt readback could not be verified")
        report("receipt_published", message_id=receipt["message_id"], receipt_id=receipt_id,
               files=[{"source_id": i, "sha256": result["files"][0]["sha256"], "url": link}
                      for i, result, link in results])


def google_service(name, version, scope, refresh_key):
    import google_auth_httplib2
    import httplib2
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    credentials = Credentials(
        token=None, refresh_token=os.environ[refresh_key], client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"], token_uri="https://oauth2.googleapis.com/token",
        scopes=[scope],
    )
    return build(name, version, http=google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=25)),
                 cache_discovery=False)


def run(gmail, drive, registry, *, account, query, words, limit, max_pages, writing, deadline):
    if gmail.account().casefold() != account:
        raise ReceiverError("connected Gmail account does not match the configured account")
    drive.check_root(writing)
    registry.check(writing)
    owner = uuid4().hex
    if writing:
        registry.lock(account, owner)
    attempts = 0
    failed = False
    try:
        for message_id in gmail.message_ids(query, max_pages, deadline):
            if attempts >= limit or time.monotonic() >= deadline:
                break
            if registry.seen(message_id):
                continue
            attempts += 1
            try:
                receipt, files = gmail.prepare(message_id, words)
                if writing:
                    registry.publish(receipt, files, drive)
                else:
                    report("dry_run_message", message_id=message_id,
                           files=[{"filename": item.name, "sha256": item.sha256, "size_bytes": len(item.data)}
                                  for item in files])
            except Exception as error:
                failed = True
                report("message_failed", message_id=message_id, error_type=type(error).__name__,
                       detail=str(error) if isinstance(error, ReceiverError) else None)
    finally:
        if writing:
            registry.unlock(account, owner)
    if not writing:
        report("dry_run_complete", messages_checked=attempts)
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        from pymongo import MongoClient
        account = os.environ["RECEIVER_GMAIL_ACCOUNT"].strip().casefold()
        gmail_filter = os.environ["RECEIVER_GMAIL_QUERY"].strip()
        query = f"has:attachment ({gmail_filter})"
        words = [word.strip().casefold() for word in os.environ.get("RECEIVER_STOP_WORDS", "").splitlines()
                 if word.strip()]
        limit = int(os.environ.get("RECEIVER_LIMIT", "1"))
        max_pages = int(os.environ.get("RECEIVER_MAX_PAGES", "10"))
        if not account or not gmail_filter or limit < 1 or max_pages < 1:
            raise ReceiverError("account, Gmail query and positive limits are required")
        writing = not args.dry_run and os.environ.get("RECEIVER_WRITE_ENABLED") == "true"
        gmail = Gmail(google_service("gmail", "v1", GMAIL_SCOPE, "GMAIL_REFRESH_TOKEN"))
        drive = Drive(google_service("drive", "v3", DRIVE_SCOPE, "DRIVE_REFRESH_TOKEN"),
                      os.environ["RECEIVER_DRIVE_ROOT_ID"])
        with MongoClient(os.environ["RECEIVER_MONGODB_URI"], serverSelectionTimeoutMS=8000,
                         timeoutMS=15000, retryWrites=True, w="majority") as client:
            return run(gmail, drive, Registry(client[os.environ["RECEIVER_DATABASE"]]),
                       account=account, query=query, words=words, limit=limit, max_pages=max_pages,
                       writing=writing, deadline=time.monotonic() + 240)
    except Busy as error:
        report("receiver_skipped", detail=str(error))
        return 0
    except Exception as error:
        report("receiver_failed", error_type=type(error).__name__,
               detail=str(error) if isinstance(error, (ReceiverError, KeyError)) else None)
        return 1


if __name__ == "__main__":
    sys.exit(main())
