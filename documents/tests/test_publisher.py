"""Offline end-to-end publication. All data and scans are synthetic."""

from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bson.int64 import Int64
from pymongo.errors import AutoReconnect, BulkWriteError

from documents import storedoc
from documents.object_store import ObjectStore
from documents.publisher import PublicationError, preview, publish
from documents.tests.memory_database import MemoryDatabase
from documents.tests.test_build_plan import fixture, part
from documents.tests.test_object_store import ClientError
from documents.tests.test_pdf_pilot import _example, _font


class Objects:
    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self):
        self.data = {}
        self.puts = 0

    def put_object(self, *, Bucket, Key, Body, ContentType, ContentMD5, IfNoneMatch):
        assert Bucket == "output" and IfNoneMatch == "*"
        self.puts += 1
        if Key in self.data:
            raise ClientError(412)
        self.data[Key] = (Body, ContentType)
        return {"VersionId": "test-version"}

    def get_object(self, *, Bucket, Key, VersionId=None):
        assert VersionId in (None, "test-version")
        data, content = self.data[Key]
        return {"Body": BytesIO(data), "VersionId": "test-version",
                "ContentLength": len(data), "ContentType": content}


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.font = _font()
        self.original, pages = _example(self.font)
        source, receipt, ocr, _ = fixture(self.original, pages)
        self.db = MemoryDatabase()
        self.db.sources.insert_one(source)
        self.db.receipts.insert_one(receipt)
        self.db.ocr_results.insert_one(ocr)
        self.db.counters.insert_one({"_id": "sources", "sequence": 1})
        self.objects = Objects()
        reader = Objects()
        reader.data["test.pdf"] = (self.original, "application/pdf")
        self.store = ObjectStore(reader, self.objects, original_bucket="test", output_bucket="output")
        storedoc.install_schema(self.db)

    def run_build(self, key="op1", **changes):
        args = dict(source_id=1, build_id=key, actor_id="operator", reason="initial")
        return publish(self.db, self.store, self.font, **{**args, **changes})

    def approval(self, corrected, parents):
        info = preview(self.db, self.store, source_id=1, corrected=corrected)
        return dict(corrected=corrected, predecessors=parents, base_generation=info["base_generation"],
                    expected_analysis_revision_id=info["analysis_revision_id"], reason="correction")

    def test_preview_does_not_publish(self):
        info = preview(self.db, self.store, source_id=1)
        self.assertEqual(info["page_count"], 3)
        self.assertEqual(info["document_count"], 2)
        self.assertEqual(info["members"], [])
        self.assertEqual(self.objects.puts, 0)
        self.assertIsNone(self.db.document_builds.find_one({}))
        self.assertEqual(self.db.counters.find_one({"_id": "documents"})["sequence"], 0)

    def test_complete_set_replay_and_privacy(self):
        result = self.run_build()
        self.assertEqual(result["members"], [{"document_id": 1, "revision": 1},
                                             {"document_id": 2, "revision": 1}])
        self.assertEqual(result["generation"], 1)
        self.assertEqual(len(self.objects.data), 3)
        doc = self.db.documents.find_one({"_id": 1})
        self.assertEqual(doc["source_pages"], {"from": 1, "to": 2})
        self.assertEqual(doc["source_id"], 1)
        self.assertEqual(doc["file"]["page_count"], 2)
        self.assertEqual(doc["file"]["version_id"], "test-version")
        self.assertEqual(doc["text"], "Первый лист\fВторой лист")
        self.assertEqual(self.db.document_revisions.find_one({"document_id": 1})["card"], doc)
        build = self.db.document_builds.find_one({"_id": "op1"})
        self.assertNotIn("test-response", repr(build))
        self.assertNotIn("Первый", repr(result))
        snapshot = self.objects.data[build["snapshot"]["object_key"]][0]
        self.assertNotIn(b"must_not_be_copied", snapshot)
        self.assertEqual(self.run_build(), result)
        self.assertEqual(self.objects.puts, 3)
        storedoc.install_schema(self.db)
        self.assertEqual(self.db.counters.find_one({"_id": "documents"})["sequence"], 2)
        with self.assertRaisesRegex(PublicationError, "build_id_reused"):
            self.run_build(reason="different")
        with self.assertRaisesRegex(PublicationError, "generation_changed"):
            self.run_build("other")

    def test_unavailable_last_upload_resumes_reservation(self):
        put = self.objects.put_object

        def fail(**params):
            if params["Key"].startswith("documents/2/"):
                raise TimeoutError
            return put(**params)

        with patch.object(self.objects, "put_object", fail), self.assertRaises(TimeoutError):
            self.run_build()
        self.assertFalse(self.db.documents.rows or self.db.document_revisions.rows)
        self.assertEqual(self.db.document_builds.rows["op1"]["state"], "prepared")
        self.assertEqual(len(self.objects.data), 2)
        self.assertEqual(self.run_build()["generation"], 1)
        self.assertEqual(len(self.objects.data), 3)
        self.assertEqual(self.db.counters.rows["documents"]["sequence"], 2)

    def test_commit_failure_rolls_back_all_cards(self):
        self.run_build()
        changes = self.approval([part(1, 1), part(2, 3)], [[1], [2]])
        before = deepcopy(self.db.documents.rows)
        with patch.object(self.db.document_revisions, "insert_many", side_effect=AutoReconnect()), \
                self.assertRaises(AutoReconnect):
            self.run_build("op2", **changes)
        self.assertEqual(self.db.documents.rows, before)
        self.assertEqual(self.db.document_builds.rows["op2"]["state"], "prepared")
        self.assertEqual(self.run_build("op2", **changes)["generation"], 2)

    def test_lost_commit_reply_is_reconciled(self):
        original = self.db.with_transaction

        def lost(callback, **kwargs):
            result = original(callback, **kwargs)
            if callback.__name__ in ("prepare", "write"):
                raise AutoReconnect()
            return result

        with patch.object(self.db, "with_transaction", lost):
            self.assertEqual(self.run_build()["generation"], 1)
        self.assertEqual(len(self.db.document_revisions.rows), 2)

    def test_changed_ocr_after_upload_prevents_commit(self):
        put = self.objects.put_object

        def change(**params):
            self.db.ocr_results.rows[1]["analysis"]["raw_response"] = "changed"
            return put(**params)

        with patch.object(self.objects, "put_object", change), \
                self.assertRaisesRegex(PublicationError, "input_changed"):
            self.run_build()
        self.assertFalse(self.db.documents.rows or self.db.document_revisions.rows)
        self.assertEqual(self.db.document_builds.rows["op1"]["state"], "needs_review")

    def test_approval_and_revision_history(self):
        original = self.run_build()
        changes = self.approval([part(1, 1), part(2, 3)], [[1], [2]])
        with self.assertRaisesRegex(PublicationError, "approval_digest_required"):
            self.run_build("bad", base_generation=1, predecessors=[[1], [2]])
        with self.assertRaisesRegex(PublicationError, "approval_digest_mismatch"):
            self.run_build("bad", **{**changes, "corrected": [part(1, 2), part(3, 3)]})
        result = self.run_build("op2", **changes)
        self.assertEqual(result["members"], [{"document_id": 1, "revision": 2},
                                             {"document_id": 2, "revision": 2}])
        self.assertEqual(self.db.documents.rows[2]["source_pages"]["from"], 2)
        self.assertEqual(self.run_build(), original)
        self.assertEqual(len(self.db.document_revisions.rows), 4)

    def test_merge_and_split_preserve_parents(self):
        self.run_build()
        self.run_build("merge", **self.approval([part(1, 3)], [[1, 2]]))
        self.assertEqual(self.db.documents.rows[1]["status"], "retired")
        self.assertEqual(self.db.documents.rows[2]["status"], "retired")
        merged = self.db.document_revisions.find_one({"document_id": 3})
        self.assertEqual([p["document_id"] for p in merged["parents"]], [1, 2])
        result = self.run_build("split", **self.approval([part(1, 2), part(3, 3)], [[3], [3]]))
        self.assertEqual([m["document_id"] for m in result["members"]], [4, 5])
        self.assertEqual(self.db.documents.rows[3]["status"], "retired")
        self.assertEqual(len(self.db.document_revisions.rows), 8)

    def test_two_prepared_operations_only_one_wins(self):
        with patch.object(self.objects, "put_object", side_effect=TimeoutError), \
                self.assertRaises(TimeoutError):
            self.run_build()
        winner = self.run_build("other")
        with self.assertRaisesRegex(PublicationError, "generation_changed"):
            self.run_build()
        self.assertEqual(self.run_build("other"), winner)
        self.assertEqual(self.db.document_builds.rows["op1"]["state"], "needs_review")
        self.assertEqual(len(self.db.documents.rows), 2)

    def test_replay_checks_files_and_records(self):
        self.run_build()
        card = self.db.documents.rows[1]
        key = card["file"]["object_key"]
        data, mime = self.objects.data[key]
        self.objects.data[key] = (b"x" + data[1:], mime)
        with self.assertRaisesRegex(ValueError, "object_hash_mismatch"):
            self.run_build()
        self.objects.data[key] = (data, mime)
        card["file"]["version_id"] = "changed"
        with self.assertRaisesRegex(PublicationError, "unconfirmed_card"):
            self.run_build()

    def test_missing_unique_index_prevents_write(self):
        self.db.document_builds.indexes.clear()
        with self.assertRaisesRegex(PublicationError, "schema_not_ready"):
            self.run_build()
        self.assertEqual(self.objects.puts, 0)

    def test_existing_unmanaged_collection_blocks_installation(self):
        self.db.documents.insert_one({"_id": 16})
        with self.assertRaisesRegex(PublicationError, "invalid_counter"):
            storedoc.install_schema(self.db)
        self.assertEqual(self.db.counters.rows["documents"]["sequence"], 0)

    def test_bulk_duplicate_is_not_retried_as_network_error(self):
        conflict = BulkWriteError({"writeErrors": [{"code": 11000, "errmsg": "private"}]})
        with patch.object(self.db.document_revisions, "insert_many", side_effect=conflict), \
                self.assertRaisesRegex(PublicationError, "publication_conflict"):
            self.run_build()
        self.assertFalse(self.db.documents.rows or self.db.document_revisions.rows)
        build = self.db.document_builds.rows["op1"]
        self.assertEqual(build["state"], "needs_review")
        self.assertNotIn("private", repr(build))

    def test_invalid_input_on_retry_requires_review(self):
        with patch.object(self.objects, "put_object", side_effect=TimeoutError), \
                self.assertRaises(TimeoutError):
            self.run_build()
        self.db.ocr_results.rows[1]["status"] = "processing"
        with self.assertRaisesRegex(PublicationError, "input_changed"):
            self.run_build()
        self.assertEqual(self.db.document_builds.rows["op1"]["state"], "needs_review")
        self.assertFalse(self.db.documents.rows)

    def test_bson_numberlong_fields(self):
        source = self.db.sources.rows[1]
        source["receipt_id"] = Int64(source["receipt_id"])
        source["file"]["size_bytes"] = Int64(source["file"]["size_bytes"])
        self.db.ocr_results.rows[1]["page_count"] = Int64(3)
        self.assertEqual(self.run_build()["generation"], 1)

    def test_readback_compares_card_and_history_with_snapshot(self):
        self.run_build()
        self.db.documents.rows[1]["title"] = "changed"
        for record in self.db.document_revisions.rows.values():
            if record["document_id"] == 1:
                record["card"]["title"] = "changed"
        with self.assertRaisesRegex(PublicationError, "unconfirmed_file"):
            self.run_build()
