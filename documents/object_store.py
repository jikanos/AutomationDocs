"""Read source scans and conditionally create immutable derivatives with boto3."""

from base64 import b64encode
from contextlib import closing
from hashlib import md5, sha256
import re


_OUTPUT_KEYS = {
    "application/json": re.compile(r"sources/[1-9][0-9]*/snapshots/([a-f0-9]{64})\.json"),
    "application/pdf": re.compile(
        r"documents/[1-9][0-9]*/revisions/[1-9][0-9]*/([a-f0-9]{64})/searchable\.pdf"
    ),
}


def _output_key(key, digest, mime_type):
    pattern = _OUTPUT_KEYS.get(mime_type) if isinstance(mime_type, str) else None
    match = pattern.fullmatch(key) if pattern and isinstance(key, str) else None
    if not match or match[1] != digest:
        raise ValueError("invalid_derivative_key")


def _version(value):
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError("invalid_object_version")
    return value


def _download(client, bucket, file, *, original=False):
    if not isinstance(file, dict) or file.get("bucket") != bucket:
        raise ValueError("unexpected_bucket")
    key, size, digest = (file.get(k) for k in ("object_key", "size_bytes", "sha256"))
    if (not isinstance(key, str) or not key.strip() or type(size) is not int or size < 1
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("invalid_object_reference")
    if original:
        if size > 10_000_000:  # Same limit as build_pdf, before fetching the scan.
            raise ValueError("invalid_source")
    else:
        _output_key(key, digest, file.get("mime_type"))

    request = {"Bucket": bucket, "Key": key}
    version = _version(file.get("version_id"))
    if version is not None:
        request["VersionId"] = version
    response = client.get_object(**request)
    with closing(response["Body"]) as body:
        received = _version(response.get("VersionId"))
        if version is not None and received != version:
            raise ValueError("object_version_mismatch")
        if response.get("ContentLength") != size:
            raise ValueError("object_size_mismatch")
        if not original and response.get("ContentType") != file["mime_type"]:
            raise ValueError("object_type_mismatch")
        data = bytearray()
        while len(data) <= size:
            chunk = body.read(min(65536, size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) != size:
            raise ValueError("object_size_mismatch")
        if sha256(data).hexdigest() != digest:
            raise ValueError("object_hash_mismatch")
        return bytes(data), received


class ObjectStore:
    """The reader only fetches originals. The writer needs PUT and GET on derivatives."""

    def __init__(self, reader, writer, *, original_bucket, output_bucket):
        if (original_bucket == output_bucket or
                not all(isinstance(b, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", b)
                        for b in (original_bucket, output_bucket))):
            raise ValueError("invalid_storage_buckets")
        self._reader = reader
        self._writer = writer
        self._original_bucket = original_bucket
        self._output_bucket = output_bucket

    @property
    def output_bucket(self):
        return self._output_bucket

    def original(self, file: dict) -> bytes:
        return _download(self._reader, self._original_bucket, file, original=True)[0]

    def read_verified(self, file: dict) -> bytes:
        return _download(self._writer, self.output_bucket, file)[0]

    def put_verified(self, key: str, data: bytes, mime_type: str) -> dict:
        if not isinstance(data, bytes) or not data:
            raise ValueError("invalid_object_data")
        digest = sha256(data).hexdigest()
        _output_key(key, digest, mime_type)
        file = {"bucket": self.output_bucket, "object_key": key, "mime_type": mime_type,
                "size_bytes": len(data), "sha256": digest}
        # Content-MD5 is a transport checksum. The archive identity is SHA-256.
        checksum = b64encode(md5(data, usedforsecurity=False).digest()).decode("ascii")
        for attempt in range(2):
            try:
                response = self._writer.put_object(
                    Bucket=self.output_bucket, Key=key, Body=data, ContentType=mime_type,
                    ContentMD5=checksum, IfNoneMatch="*",
                )
            except self._writer.exceptions.ClientError as error:
                status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 409 and attempt == 0:
                    continue  # At most one extra create-only attempt on a concurrent PUT.
                if status != 412:
                    raise
                # A previous attempt or another worker created it. Verify before reuse.
            else:
                version = _version(response.get("VersionId"))
                if version is not None:
                    file["version_id"] = version
            break
        _, received = _download(self._writer, self.output_bucket, file)
        if received is not None:
            file["version_id"] = received
        return file
