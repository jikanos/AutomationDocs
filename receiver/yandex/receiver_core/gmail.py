"""Доступ к Gmail, чтение писем и разбор MIME-вложений."""

import base64
import hashlib
import mimetypes
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses

from .diagnostics import ReceiverError


GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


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
