"""Сохранение оригиналов и проверка их контрольной суммы в Object Storage."""

import base64
import hashlib
import re
from contextlib import closing
from email.utils import formatdate
from http.client import HTTPSConnection
from urllib.parse import quote, urlencode

from .diagnostics import ReceiverError


STORAGE_HOST = "storage.yandexcloud.net"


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


def storage_key(source_id, filename):
    name = re.sub(r"[/\\\x00-\x1f\x7f]", "_", filename)
    if name in (".", ".."):
        name = "_" + name
    return f"{source_id}/{name}"
