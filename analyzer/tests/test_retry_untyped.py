"""Offline tests for reclassifying only eligible fragments of previously analyzed files."""

import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import document_analyzer as worker
from analyzer_core.contract import build_analysis
from test_ai_studio import response


class RetryUntypedTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.rows = self.db.ocr_results
        self.client = self.enterContext(patch.object(worker, "_connect"))
        self.client.return_value.__enter__.return_value.__getitem__.return_value = self.db
        self.enterContext(patch.dict(os.environ, {"ANALYZER_STOREDOC_DATABASE": "example",
                                                "ANALYZER_QUEUE_ARN": "test-queue"}))
        self.enterContext(patch.object(worker, "_bson_size", return_value=1000))
        self.send = self.enterContext(patch("analyzer_core.ai_studio.urlopen"))
        self.ctx = SimpleNamespace(token={"access_token": "private-token"}, function_folder_id="example")
        self.batch = {"mode": "retry_untyped", "dry_run": False, "source_ids": [1]}
        pages = [{"fullText": text} for text in ("unrelated", "passport", "second page", "itinerary", "  ")]
        answer = {"documents": [
            {"from": 1, "to": 1, "type": "contract", "title": "Original contract"},
            {"from": 2, "to": 3, "type": None, "title": "Private Name", "counterparty": "Private Party",
             "document_date": "1990-01-03"},
            {"from": 4, "to": 4, "type": "other", "document_date": "2026-01-02"},
            {"from": 5, "to": 5, "type": None},
        ]}
        self.ocr = {
            "_id": 1, "model": "page", "source_sha256": "a" * 64, "page_count": len(pages),
            "recognized_at": datetime.now(timezone.utc), "pages": pages,
            "analysis": {**build_analysis(1, answer, pages), "raw_response": "private original",
                         "completion_status": "stop", "status": "completed"},
        }
        self.rows.find_one.return_value = self.ocr
        self.rows.find_one_and_update.return_value = {"_id": 1}
        self.rows.update_one.return_value.matched_count = 1
        self.db.sources.find_one.return_value = {"_id": 1}
        self.reply = {"documents": [{"id": 2, "type": "passport"}, {"id": 3, "type": "itinerary_receipt"}]}
        self.send.return_value = response(self.reply)

    def assert_no_changes(self):
        self.send.assert_not_called()
        self.rows.find_one_and_update.assert_not_called()
        self.rows.update_one.assert_not_called()

    def test_preview_counts_documents_pages_and_sources_separately(self):
        for event in ({"mode": "retry_untyped"}, self.batch | {"dry_run": True}):
            with self.subTest(event=event):
                self.rows.find.return_value = [self.ocr]
                result = worker.handler(event, None)
                self.assertTrue(result["dry_run"])
                self.assertEqual(result["source_ids"], [1])
                self.assertEqual((result["eligible"], result["eligible_documents"],
                                  result["eligible_pages"], result["no_readable_text"]), (1, 2, 3, 1))
                self.assertNotIn("private original", str(result))
        self.assert_no_changes()

    def test_paid_batch_needs_an_explicit_whitelist_and_manual_invocation(self):
        queue = {"messages": [{
            "event_metadata": {"event_type": worker.YMQ_EVENT},
            "details": {"queue_id": "test-queue", "message": {"body": json.dumps(self.batch)}},
        }]}
        invalid = [queue, self.batch | queue, {"mode": "retry_untyped", "dry_run": False},
                   self.batch | {"dry_run": 0}, self.batch | {"dry_run": "false"},
                   self.batch | {"retry_id": "again"}]
        for ids in (None, [], [True], [0], [1.0], ["1"], [1, 1], list(range(1, 52))):
            invalid.append(self.batch | {"source_ids": ids})
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(RuntimeError):
                worker.handler(event, self.ctx)
        self.assert_no_changes()

    def test_single_paid_request_only_contains_readable_target_pages(self):
        old = deepcopy(self.ocr["analysis"])
        report = worker.handler(self.batch, self.ctx)
        self.assertEqual((report["written"], report["reclassified"], report["tokens"]), (1, 2, 1000))
        self.assertEqual(report["no_readable_text"], 1)
        self.send.assert_called_once()
        body = json.loads(self.send.call_args.args[0].data)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual(json.loads(body["messages"][1]["content"]), [
            {"id": 2, "pages": [{"page": 2, "text": "passport"}, {"page": 3, "text": "second page"}]},
            {"id": 3, "pages": [{"page": 4, "text": "itinerary"}]},
        ])
        self.assertNotIn("private original", str(report))
        self.assertNotIn("Private Name", str(report))
        acquire, reservation = self.rows.find_one_and_update.call_args.args
        self.assertEqual(acquire["analysis"], {"$eq": old})
        self.assertEqual(acquire["analysis_type_retry"], {"$exists": False})
        self.assertIn("analysis_type_retry", reservation["$set"])
        save, update = self.rows.update_one.call_args.args
        self.assertEqual(save["analysis_claim.id"], reservation["$set"]["analysis_claim"]["id"])
        self.assertEqual(save["analysis"], {"$eq": old})
        changes = update["$set"]
        self.assertNotIn("analysis", changes)
        self.assertNotIn("analysis.raw_response", changes)
        self.assertNotIn("analysis_type_retry", update.get("$unset", {}))
        retry = changes["analysis_type_retry"]
        self.assertEqual(json.loads(retry["raw_response"]), self.reply)
        self.assertIn("Private Name", str(retry["previous"]))
        docs = changes["analysis.documents"]
        self.assertEqual(len(docs), 4)
        for index in (0, 3):
            self.assertEqual(docs[index], old["documents"][index])
        self.assertEqual((docs[1]["type"], docs[1]["category"]), ("passport", "personal_documents"))
        self.assertEqual((docs[1]["from"], docs[1]["to"]), (2, 3))
        self.assertNotIn("Private", docs[1]["filename"])
        self.assertNotIn("1990-01-03", docs[1]["filename"])
        self.assertEqual(docs[1]["document_date"], "1990-01-03")
        self.assertEqual((docs[2]["type"], docs[2]["category"]), ("itinerary_receipt", "travel"))
        self.assertEqual(docs[2]["document_date"], "2026-01-02")

    def test_ineligible_results_never_reach_model(self):
        for delta in ({"analysis_type_retry": {"status": "failed"}},
                      {"analysis_claim": {"id": "busy"}}, {"analysis_event": {"id": "queued"}},
                      {"analysis": self.ocr["analysis"] | {"status": "failed"}},
                      {"pages": [{"fullText": " "}] * 5}, {"status": "processing"}):
            with self.subTest(delta=delta):
                self.rows.find_one.return_value = self.ocr | delta
                self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.rows.find_one.return_value = self.ocr
        self.db.sources.find_one.return_value = None
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.assert_no_changes()

    def test_bad_ranges_and_overlap_with_known_document_are_not_submitted(self):
        docs = self.ocr["analysis"]["documents"]
        docs[1]["from"] = 1
        docs[2]["to"] = 99
        self.assertEqual(worker.handler(self.batch, self.ctx)["reclassified"], 0)
        self.assert_no_changes()

    def test_lost_claim_cannot_charge_and_lost_snapshot_cannot_count_as_success(self):
        self.rows.find_one_and_update.return_value = None
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.send.assert_not_called()
        self.rows.find_one_and_update.return_value = {"_id": 1}
        self.rows.update_one.return_value.matched_count = 0
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.send.assert_called_once()

    def test_unusable_or_ambiguous_types_leave_previous_documents_intact(self):
        old = deepcopy(self.ocr["analysis"]["documents"])
        for status, items in (("content_filter", []),
                              ("length", self.reply["documents"]),
                              ("stop", [{"id": 2, "type": None}, {"id": 3, "type": "other"}]),
                              ("stop", [{"id": 1, "type": "passport"}]),
                              ("stop", [{"id": 2, "type": "logo"}, {"id": 2, "type": "passport"}])):
            with self.subTest(status=status, items=items):
                raw = json.dumps({"documents": items})
                self.send.return_value = response(None, status, raw=raw)
                result = worker.handler(self.batch, self.ctx)
                self.assertEqual((result["written"], result["reclassified"]), (0, 0))
                changes = self.rows.update_one.call_args.args[1]["$set"]
                self.assertEqual(changes["analysis_type_retry"]["raw_response"], raw)
                self.assertEqual(changes.get("analysis.documents", old), old)
                self.assertNotIn("analysis", changes)

    def test_timeout_preserves_attempt_marker_and_unstarted_ids(self):
        self.send.side_effect = TimeoutError("do not log")
        report = worker.handler(self.batch | {"source_ids": [1, 2]}, self.ctx)
        self.assertEqual(report["remaining"], [2])
        self.assertIn("1", report["failed"])
        self.assertNotIn("do not log", str(report))
        self.assertNotIn("analysis_type_retry", self.rows.update_one.call_args.args[1].get("$unset", {}))
        self.ocr["analysis_type_retry"] = {"status": "started"}
        self.assertEqual(worker.handler(self.batch, self.ctx)["written"], 0)
        self.send.assert_called_once()
