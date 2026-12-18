"""Private storage contracts exercised with entirely synthetic input, offline."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import unittest

from documents.build_plan import pdf_key, prepare, retained_ids


def part(start, end):
    return {"from": start, "to": end, "type": "other", "title": "Лист",
            "counterparty": None, "document_date": None, "content_type": "text",
            "table_pages": []}


def fixture(payload=b"test", pages=None):
    if pages is None:
        pages = [{"fullText": "Лист"} for _ in range(3)]
    digest = sha256(payload).hexdigest()
    source = {"_id": 1, "receipt_id": 2, "file": {
        "size_bytes": len(payload), "sha256": digest, "mime_type": "application/pdf",
        "bucket": "test", "object_key": "test.pdf", "version_id": "test-version",
    }}
    receipt = {"_id": 2, "body": "must_not_be_copied"}
    ocr = {"_id": 1, "source_sha256": digest, "model": "page",
           "recognized_at": datetime(2000, 1, 1, tzinfo=timezone.utc),
           "page_count": len(pages), "pages": pages,
           "analysis": {"status": "completed", "completion_status": "stop",
                        "raw_response": "test-response", "documents": [part(1, 2), part(3, 3)]}}
    return source, receipt, ocr, payload


class BuildPlanTest(unittest.TestCase):
    def setUp(self):
        self.args = fixture()
        self.source, self.receipt, self.ocr, _ = self.args

    def test_snapshot_repeatable_and_private(self):
        plan = prepare(*self.args)
        self.assertEqual(plan, prepare(*self.args))
        self.assertEqual(sha256(plan.snapshot).hexdigest(), plan.analysis_revision_id)
        self.assertIn(plan.analysis_revision_id, plan.snapshot_key)
        self.assertNotIn(b"must_not_be_copied", plan.snapshot)
        self.assertNotIn("test-response", repr(plan))
        self.assertEqual(json.loads(plan.snapshot)["source_file"]["version_id"], "test-version")
        plan.documents()[0]["title"] = "ignored"
        self.assertEqual(plan.documents()[0]["title"], "Лист")

    def test_reclassification_or_ocr_change_invalidates_snapshot(self):
        plan = prepare(*self.args)
        self.ocr["analysis"]["documents"][0]["type"] = "contract"
        second = prepare(*self.args)
        self.assertNotEqual(second.analysis_revision_id, plan.analysis_revision_id)
        self.ocr["pages"][0]["fullText"] = "Текст"
        self.assertNotEqual(second.analysis_revision_id, prepare(*self.args).analysis_revision_id)

    def test_fix_both_boundaries_without_mutating_the_analysis(self):
        before = deepcopy(self.ocr)
        old = prepare(*self.args)
        edit = [part(1, 1), part(2, 3)]
        new = prepare(*self.args, corrected=edit)
        self.assertEqual(self.ocr, before)
        self.assertEqual(json.loads(new.snapshot)["analysis"], before["analysis"])
        self.assertNotEqual(old.snapshot_key, new.snapshot_key)
        self.assertIn("P2-3", new.documents()[1]["filename"])
        self.assertEqual(retained_ids([1, 2], [[1], [2]]), [1, 2])

    def test_split_merge_and_first_issue(self):
        self.assertEqual(retained_ids([], [[], []]), [None, None])
        self.assertEqual(retained_ids([1, 2], [[1], [1], [2]]), [None, None, 2])
        self.assertEqual(retained_ids([1, 2], [[1, 2]]), [None])
        self.assertEqual(retained_ids([1, 2], [[2], [1]]), [2, 1])
        for bad in ([[1]], [[1], [3]], [[1, 1], [2]], [[1], [2], []], [[1, 2], [2]]):
            with self.assertRaises(ValueError):
                retained_ids([1, 2], bad)

    def test_no_partial_output_for_gaps_overlaps_or_bad_bounds(self):
        for docs in ([part(1, 2)], [part(2, 3)], [part(1, 2), part(2, 3)],
                     [part(1, 1), part(3, 3)], [part(1, 4)], [part(True, 3)],
                     [part(1, 0), part(1, 3)], []):
            with self.subTest(docs=docs), self.assertRaises(ValueError):
                prepare(*self.args, corrected=docs)

    def test_reject_broken_lineage_and_incomplete_inputs(self):
        for index, key, value in [(0, "receipt_id", None), (1, "_id", 1), (2, "_id", 2),
                                  (2, "source_sha256", "bad"), (2, "status", "processing"),
                                  (2, "model", "table"), (2, "page_count", 1),
                                  (2, "recognized_at", None), (2, "analysis", {"status": "failed"})]:
            args = deepcopy(self.args)
            args[index][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                prepare(*args)
        for payload in (b"bad", b"fail"):
            with self.assertRaisesRegex(ValueError, "source_(size|hash)_mismatch"):
                prepare(*self.args[:3], payload)

    def test_broken_metadata_and_incomplete_reply(self):
        for key, value in (("type", "invalid"), ("document_date", "2000-02-31"),
                           ("counterparty", 1), ("content_type", None)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                prepare(*self.args, corrected=[{**part(1, 3), key: value}])
        self.ocr["analysis"]["completion_status"] = "length"
        with self.assertRaisesRegex(ValueError, "analysis_not_ready"):
            prepare(*self.args)

    def test_legacy_and_table_review(self):
        self.ocr["analysis"].pop("status")
        self.ocr["analysis"].pop("completion_status")
        item = self.ocr["analysis"]["documents"][1]
        item["content_type"] = "mixed"
        for pages in ([], [1], [3, 3], [True]):
            item["table_pages"] = pages
            plan = prepare(*self.args)
            self.assertTrue(plan.documents()[1]["table_review"])
            self.assertEqual(plan.documents()[1]["table_pages"], [])
            self.assertEqual(json.loads(plan.snapshot)["analysis"]["documents"][1]["table_pages"], pages)
        item["table_pages"] = [3]
        self.assertFalse(prepare(*self.args).documents()[1]["table_review"])

    def test_storage_key_independent_of_filename(self):
        digest = sha256(b"test").hexdigest()
        self.assertEqual(pdf_key(1, 2, digest), f"documents/1/revisions/2/{digest}/searchable.pdf")
        for args in ((True, 1, digest), (1, 0, digest), (1, 1, "../")):
            with self.assertRaisesRegex(ValueError, "invalid_pdf_identity"):
                pdf_key(*args)


if __name__ == "__main__":
    unittest.main()
