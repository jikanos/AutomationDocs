"""Read Gmail attachments and report their integrity for the cloud pilot."""
import base64
import hashlib
import json
import mimetypes
import os
import sys
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser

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

    def message_ids(self, query, limit):
        page = self.api.list(userId="me", q=query, maxResults=limit).execute()
        return [row["id"] for row in page.get("messages", [])][:limit]

    def _raw(self, message_id):
        encoded = self.api.get(userId="me", id=message_id, format="raw").execute()["raw"]
        return BytesParser(policy=policy.default).parsebytes(decode_data(encoded))

    def download_attachment(self, message_id, part):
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
                self._raw(message_id), part["filename"], content_id_of(part), size
            )
        if len(data) != size:
            raise ReceiverError("Gmail attachment size mismatch")
        mime = part.get("mimeType") or "application/octet-stream"
        if mime == "application/octet-stream":
            mime = mimetypes.guess_type(part["filename"])[0] or mime
        return Attachment(part["filename"], mime, data)

    def attachment_parts(self, message_id):
        message = self.api.get(userId="me", id=message_id, format="full").execute()
        return (part for part in mime_parts(message["payload"]) if part.get("filename"))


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
    return details


def run(gmail, *, account, query, limit):
    if gmail.account().casefold() != account:
        raise ReceiverError("connected Gmail account does not match the configured account")
    ids = gmail.message_ids(query, limit)
    files_ok = files_failed = messages_failed = 0
    for message_id in ids:
        try:
            parts = list(gmail.attachment_parts(message_id))
        except Exception as error:
            messages_failed += 1
            report("gmail_message_failed", message_id=message_id, **error_summary(error))
            continue
        report("gmail_message_read", message_id=message_id, attachment_count=len(parts))
        for part in parts:
            try:
                attachment = gmail.download_attachment(message_id, part)
            except Exception as error:
                files_failed += 1
                report("gmail_attachment_failed", message_id=message_id, filename=part["filename"],
                       **error_summary(error))
                continue
            files_ok += 1
            report("gmail_attachment_read", message_id=message_id, filename=attachment.name,
                   mime_type=attachment.mime_type, size_bytes=len(attachment.data), sha256=attachment.sha256)
    summary = {
        "status": "failed" if files_failed or messages_failed else "ok",
        "messages_matched": len(ids),
        "messages_failed": messages_failed,
        "files_read": files_ok,
        "files_failed": files_failed,
    }
    report("gmail_pilot_complete", **summary)
    return summary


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


def execute_pilot():
    try:
        account = os.environ["RECEIVER_GMAIL_ACCOUNT"].strip().casefold()
        gmail_filter = os.environ.get("RECEIVER_GMAIL_QUERY", "").strip()
        query = f"has:attachment ({gmail_filter})" if gmail_filter else "has:attachment"
        limit = int(os.environ.get("RECEIVER_LIMIT", "1"))
        if not account or not 1 <= limit <= 500:
            raise ReceiverError("Gmail account and a message limit between 1 and 500 are required")
        with gmail_service() as service:
            return run(Gmail(service), account=account, query=query, limit=limit)
    except Exception as error:
        details = error_summary(error)
        report("gmail_pilot_failed", **details)
        return {"status": "failed", **details}


def handler(event, context):
    result = execute_pilot()
    return {
        "statusCode": 200 if result["status"] == "ok" else 502,
        "headers": {"Content-Type": "application/json"},
        "isBase64Encoded": False,
        "body": json.dumps(result, ensure_ascii=False),
    }


def main():
    return int(execute_pilot()["status"] != "ok")


if __name__ == "__main__":
    sys.exit(main())
