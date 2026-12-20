"""Synthetic S3 responses only. No credentials, SDK, or network required."""

from base64 import b64encode
from hashlib import md5, sha256
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, call

from documents.object_store import ObjectStore


PDF = "application/pdf"
JSON = "application/json"
DATA = b"synthetic"
DIGEST = sha256(DATA).hexdigest()
KEY = f"documents/1/revisions/1/{DIGEST}/searchable.pdf"
SNAPSHOT = f"sources/1/snapshots/{DIGEST}.json"


class ClientError(Exception):
    def __init__(self, status):
        self.response = {"ResponseMetadata": {"HTTPStatusCode": status}}


def response(data=DATA, **extra):
    return {"Body": BytesIO(data), "ContentLength": len(data), "ContentType": PDF, **extra}


class ObjectStoreTest(TestCase):
    def setUp(self):
        self.reader, self.writer = Mock(), Mock()
        self.writer.exceptions.ClientError = ClientError
        self.store = ObjectStore(self.reader, self.writer, original_bucket="input", output_bucket="out")
        self.source = {"bucket": "input", "object_key": "1/test.pdf", "size_bytes": len(DATA),
                       "sha256": DIGEST, "version_id": "v1"}

    def test_isolated_buckets_and_keys(self):
        for bucket in ("", None, "input", "INPUT", "input/", "out "):
            with self.assertRaises(ValueError):
                ObjectStore(self.reader, self.writer, original_bucket="input", output_bucket=bucket)
        with self.assertRaises(ValueError):
            self.store.original(dict(self.source, bucket="out"))
        with self.assertRaises(ValueError):
            self.store.read_verified(self.source)
        for key, mime in (("1/test.pdf", PDF), (KEY, JSON), (SNAPSHOT, PDF),
                          (KEY.replace(DIGEST, "0" * 64), PDF)):
            with self.assertRaises(ValueError):
                self.store.put_verified(key, DATA, mime)
        self.assertFalse(self.reader.mock_calls or self.writer.mock_calls)

    def test_source_pins_version_and_limits_size_before_read(self):
        for overrides in ({"size_bytes": 10_000_001}, {"size_bytes": True},
                          {"sha256": ""}, {"version_id": " "}):
            with self.assertRaises(ValueError):
                self.store.original(dict(self.source, **overrides))
        self.reader.get_object.assert_not_called()
        reply = response(VersionId="v1")
        self.reader.get_object.return_value = reply
        self.assertEqual(self.store.original(self.source), DATA)
        self.reader.get_object.assert_called_once_with(Bucket="input", Key="1/test.pdf", VersionId="v1")
        self.assertTrue(reply["Body"].closed)
        self.assertFalse(self.writer.mock_calls)

    def test_mismatch_and_stream_cleanup(self):
        for reply, reason in [
            (response(), "version"),
            (response(VersionId="v2"), "version"),
            (response(VersionId="v1", ContentLength=0), "size"),
            (response(DATA[:-1], VersionId="v1", ContentLength=len(DATA)), "size"),
            (response(DATA + b"x", VersionId="v1", ContentLength=len(DATA)), "size"),
            (response(DATA[::-1], VersionId="v1"), "hash"),
        ]:
            with self.subTest(reason=reason):
                self.reader.get_object.return_value = reply
                with self.assertRaisesRegex(ValueError, "object_" + reason + "_mismatch"):
                    self.store.original(self.source)
                self.assertTrue(reply["Body"].closed)

    def test_create_and_read_back_exact_revision(self):
        self.writer.put_object.return_value = {"VersionId": "v2"}
        self.writer.get_object.side_effect = [response(VersionId="v2"), response(VersionId="v2")]
        file = self.store.put_verified(KEY, DATA, PDF)
        self.writer.put_object.assert_called_once_with(
            Bucket="out", Key=KEY, Body=DATA, ContentType=PDF, IfNoneMatch="*",
            ContentMD5=b64encode(md5(DATA, usedforsecurity=False).digest()).decode("ascii"),
        )
        self.assertEqual(file, {"bucket": "out", "object_key": KEY, "mime_type": PDF,
                                "version_id": "v2", "sha256": DIGEST, "size_bytes": len(DATA)})
        self.assertEqual(self.store.read_verified(file), DATA)
        self.assertEqual(self.writer.get_object.call_args_list,
                         [call(Bucket="out", Key=KEY, VersionId="v2")] * 2)

    def test_unversioned_snapshot(self):
        self.writer.put_object.return_value = {}
        self.writer.get_object.return_value = response(ContentType=JSON)
        file = self.store.put_verified(SNAPSHOT, DATA, JSON)
        self.assertNotIn("version_id", file)
        self.writer.get_object.assert_called_once_with(Bucket="out", Key=SNAPSHOT)

    def test_concurrent_put_and_verified_reuse(self):
        self.writer.put_object.side_effect = [ClientError(409), ClientError(412)]
        self.writer.get_object.return_value = response(VersionId="existing")
        self.assertEqual(self.store.put_verified(KEY, DATA, PDF)["version_id"], "existing")
        self.assertEqual([c.kwargs["IfNoneMatch"] for c in self.writer.put_object.call_args_list],
                         ["*", "*"])
        self.writer.get_object.assert_called_once_with(Bucket="out", Key=KEY)

    def test_different_existing_or_corrupt_new_object_stops_publication(self):
        self.writer.put_object.side_effect = [ClientError(412), {}, {}]
        self.writer.get_object.side_effect = [response(DATA[::-1]), response(b"x"),
                                              response(ContentType=JSON)]
        for reason in ("hash", "size", "type"):
            with self.assertRaisesRegex(ValueError, "object_" + reason + "_mismatch"):
                self.store.put_verified(KEY, DATA, PDF)
        self.assertEqual(self.writer.put_object.call_count, 3)

    def test_failures_propagate(self):
        self.writer.put_object.side_effect = [
            ClientError(409), ClientError(409), ClientError(403), TimeoutError(),
        ]
        for error in (ClientError, ClientError, TimeoutError):
            with self.assertRaises(error):
                self.store.put_verified(KEY, DATA, PDF)
        self.assertEqual(self.writer.put_object.call_count, 4)
        self.writer.get_object.assert_not_called()
