"""Preview or submit unanalyzed OCR results through the existing YMQ publisher."""

import argparse
from collections import Counter
from datetime import datetime
import json
import re
import time


FILTER = {
    "model": "page", "status": {"$exists": False},
    "analysis": {"$exists": False}, "analysis_event": {"$exists": False},
    "analysis_claim": {"$exists": False},
}
# Match the analyzer's text fallbacks. Only identifiers and metadata leave StoreDoc.
TEXT_FIELDS = ("pages.fullText", "pages.full_text", "pages.blocks.lines.text",
               "pages.blocks.lines.words.text")


def _scan(db):
    """Keep only IDs, hashes, timestamps and page counts in the plan."""
    pending = {}
    excluded = Counter()
    results = db.ocr_results
    pipeline = [
        {"$match": FILTER},
        {"$project": {
            "source_sha256": 1, "recognized_at": 1, "page_count": 1,
            "actual": {"$cond": [{"$isArray": "$pages"}, {"$size": "$pages"}, -1]},
        }},
    ]
    for row in results.aggregate(pipeline):
        sid, count = row["_id"], row.get("page_count")
        digest, stamp = row.get("source_sha256"), row.get("recognized_at")
        if (type(sid) is not int or not 0 < sid < 2**63 or type(count) is not int or count < 1
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(stamp, datetime) or row["actual"] != count):
            excluded["incomplete"] += 1
        else:
            pending[sid] = (digest, stamp, count)

    if not pending:
        return pending, dict(excluded)
    readable = {**FILTER, "$or": [{field: {"$regex": r"\S"}} for field in TEXT_FIELDS]}
    readable_ids = {row["_id"] for row in results.find(readable, {"_id": 1})}
    for sid in pending.keys() - readable_ids:
        del pending[sid]
        excluded["no_readable_text"] += 1

    # A missing original or a changed file must not start a paid analysis.
    ids = list(pending)
    for start in range(0, len(ids), 200):
        batch = ids[start:start + 200]
        sources = db.sources.find({"_id": {"$in": batch}}, {"file.sha256": 1})
        hashes = {s["_id"]: s["file"].get("sha256") for s in sources if isinstance(s.get("file"), dict)}
        for sid in batch:
            if pending[sid][0] != hashes.get(sid):
                del pending[sid]
                excluded["source_mismatch"] += 1
    return pending, dict(excluded)


def run_backfill(database, *, dry_run=True, limit=None, publisher=None):
    """Plan a batch. Writes require explicit opt-in and a positive source limit."""
    if type(dry_run) is not bool or (limit is not None and (type(limit) is not int or limit < 1)):
        raise ValueError("invalid_backfill_parameters")
    if not dry_run and (limit is None or publisher is None):
        raise ValueError("backfill_requires_limit_and_publisher")

    started = time.monotonic()
    candidates, excluded = _scan(database)
    selected = sorted(candidates)[:limit]
    report = {
        "dry_run": dry_run, "eligible": len(candidates),
        "eligible_pages": sum(row[2] for row in candidates.values()),
        "selected": len(selected), "sample_ids": selected[:10], "excluded": excluded,
        "queued": 0, "queue_failed": 0,
    }
    if dry_run:
        return report

    skipped = Counter()
    # Leave headroom for the last send and StoreDoc acknowledgement in a 10-minute worker.
    for sid in selected:
        if time.monotonic() - started >= 480:
            report["stopped"] = "time_budget"
            break
        one = {"queued": 0, "queue_failed": 0}
        outcome = publisher(database, sid, one, expected=candidates[sid])
        if outcome == "queued":
            report["queued"] += 1
        elif outcome == "queue_failed":
            # The existing pending event remains available to the normal OCR retry path.
            report.update(queue_failed=1, stopped="queue_failed", failed_source_id=sid,
                          queue_error=one.get("queue_error", "send_failed"))
            break
        else:
            skipped[outcome] += 1
    report["skipped"] = dict(skipped)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="Maximum number of sources in this batch")
    parser.add_argument("--send", action="store_true", help="Send jobs to YMQ, which may start paid analysis")
    args = parser.parse_args()
    if args.send and args.limit is None:
        parser.error("--send requires --limit")
    from storedoc_ocr import handler
    params = {"mode": "backfill_analysis", "dry_run": not args.send}
    if args.limit is not None:
        params["limit"] = args.limit
    result = handler(params, None)
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main())
