"""Offline checks for explicit backlog publication. No message goes to YMQ."""

from datetime import datetime
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import mongomock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import backfill_analysis as batch
import storedoc_ocr as ocr


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.results = self.db.ocr_results
        self.connect = self.enterContext(patch.object(ocr, "storedoc_database"))
        self.connect.return_value.__enter__.return_value = self.db
        self.send = self.enterContext(patch.object(ocr, "send_event"))
        self.config = self.enterContext(patch.object(ocr, "queue_diagnostics",
                                                     return_value={"queue_configured": True}))
        for name in ("run", "VisionOCR", "CloudStorage"):
            self.enterContext(patch.object(ocr, name, side_effect=AssertionError(name)))

    def add(self, sid, **changes):
        self.db.sources.insert_one({"_id": sid, "file": {"sha256": "a" * 64}})
        self.results.insert_one({
            "_id": sid, "source_sha256": "a" * 64, "recognized_at": datetime(2026, 12, 15),
            "model": "page", "page_count": 1, "pages": [{"fullText": "local fixture"}], **changes,
        })

    def invoke(self, **args):
        return ocr.handler({"mode": "backfill_analysis", **args}, None)

    def test_preview_counts_only_eligible_sources_and_never_touches_queue(self):
        self.add(9)
        self.add(1, pages=[{}, {"fullText": "readable"}], page_count=2)
        self.add(2, analysis={})
        self.add(3, analysis_event={"id": "b"*24})
        self.add(4, analysis_event={"id": "c"*24, "pending": True})
        self.add(5, analysis_claim={"id": "active"})
        self.add(6, status="damaged_duplicate")
        self.add(7, status="deferred")
        self.add(8, status="processing")
        self.add(10, model="table")
        self.add(11, analysis=None)
        before = list(self.results.find())
        report = self.invoke()
        self.assertEqual((report["dry_run"], report["eligible"], report["eligible_pages"]), (True, 2, 3))
        self.assertEqual(report["sample_ids"], [1, 9])
        self.assertNotIn("fixture", json.dumps(report))
        self.assertEqual(list(self.results.find()), before)
        self.send.assert_not_called()
        self.config.assert_not_called()

    def test_readable_page_formats_and_bad_records(self):
        self.add(1, pages=[{"full_text": "text"}])
        self.add(2, pages=[{"blocks": [{"lines": [{"text": "line"}]}]}])
        self.add(3, pages=[{"blocks": [{"lines": [{"words": [{"text": "word"}]}]}]}])
        self.add(4, pages=[{"fullText": "   "}])
        self.add(5, page_count=2)
        self.add(6, source_sha256="b" * 64)
        self.add(7)
        self.db.sources.delete_one({"_id": 7})
        self.add(8, recognized_at=None)
        self.add(9, pages=[])
        self.add(10, page_count=True)
        self.add(11, source_sha256="bad")
        report = self.invoke(dry_run=False, limit=20)
        self.assertEqual(report["sample_ids"], [1, 2, 3])
        self.assertEqual(report["excluded"], {"source_mismatch": 2, "incomplete": 5, "no_readable_text": 1})
        self.assertEqual([x.args[0] for x in self.send.call_args_list], [1, 2, 3])

    def test_explicit_limit_and_repeated_runs_preserve_existing_results(self):
        for sid in (1150, 1019, 10, 1020):
            self.add(sid)
        self.assertEqual(self.invoke(limit=2)["selected"], 2)
        self.assertEqual(self.invoke(limit=2, dry_run=False)["queued"], 2)
        self.assertEqual(self.invoke(limit=2, dry_run=False)["queued"], 2)
        self.assertEqual(self.invoke(limit=2, dry_run=False)["queued"], 0)
        self.assertEqual([x.args[0] for x in self.send.call_args_list], [10, 1019, 1020, 1150])
        for r in self.results.find():
            self.assertNotIn("pending", r["analysis_event"])
            self.assertEqual(r["pages"], [{"fullText": "local fixture"}])

    def test_failure_retains_the_original_event_and_stops_before_next_source(self):
        for sid in (1, 2, 3):
            self.add(sid)
        self.send.side_effect = [None, RuntimeError("YMQ SendMessage HTTP 403")]
        report = self.invoke(dry_run=False, limit=3)
        self.assertEqual((report["queued"], report["queue_failed"], report["failed_source_id"]), (1, 1, 2))
        self.assertEqual(report["queue_error"], "HTTP 403")
        self.assertTrue(self.results.find_one({"_id": 2})["analysis_event"]["pending"])
        self.assertEqual(self.invoke()["sample_ids"], [3])
        self.assertEqual(self.send.call_count, 2)

    def test_races_and_stale_snapshots_are_skipped(self):
        self.add(1)
        self.add(2)
        def race(db, sid, summary, **kwargs):
            changes = {"analysis": {}} if sid == 1 else {"recognized_at": datetime(2026, 12, 16)}
            self.results.update_one({"_id": sid}, {"$set": changes})
            return ocr.publish_analysis(db, sid, summary, **kwargs)
        report = batch.run_backfill(self.db, dry_run=False, limit=2, publisher=race)
        self.assertEqual(report["skipped"], {"already_analyzed": 1, "snapshot_changed": 1})
        self.send.assert_not_called()

    def test_invalid_args_and_missing_config_cannot_start_paid_processing(self):
        for options in ({"dry_run": False}, {"dry_run": "false"}, {"dry_run": 0}, {"limit": 0},
                        {"limit": None}, {"limit": True}, {"limit": "1"}, {"limit": -1},
                        {"source_id": 99}, {"messages": []}, {"send": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.invoke(**options)
        self.config.return_value = {"queue_configured": False}
        self.assertEqual(self.invoke(dry_run=False, limit=1)["stopped"], "queue_not_configured")
        self.connect.assert_not_called()
        self.send.assert_not_called()

    def test_time_budget_does_not_create_unsent_jobs(self):
        self.add(1)
        with patch.object(batch.time, "monotonic", side_effect=[0, 481]):
            report = self.invoke(dry_run=False, limit=1)
        self.assertEqual(report["stopped"], "time_budget")
        self.assertEqual(self.invoke()["eligible"], 1)
        self.send.assert_not_called()
