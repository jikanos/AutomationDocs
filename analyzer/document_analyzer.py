"""Analyze queued OCR results and recover failed or unanswered requests manually."""

import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path

from analyzer_core.ai_studio import MODEL, analyze, prepare_pages, result_status
from analyzer_core.contract import ContractError, build_analysis, decode_answer
from analyzer_core.reclassify import classify, select_targets, update_types

BSON_LIMIT = 16 * 1024 * 1024
CLAIM_DURATION = timedelta(minutes=4)
# Reserve time for one final 90-second generation and StoreDoc I/O in a 3-minute invocation.
RETRY_START_WINDOW = 65
MAX_RETRY_SOURCES = 20
MAX_PENDING_SOURCES = 50
# Let normal queue deliveries and retries finish before allowing manual recovery.
PENDING_MIN_AGE = timedelta(hours=1)
TEXT_FIELDS = ("pages.fullText", "pages.full_text", "pages.blocks.lines.text",
               "pages.blocks.lines.words.text")
YMQ_EVENT = "yandex.cloud.events.messagequeue.QueueMessage"


def _bson_size(record):
    from bson import BSON

    return len(BSON.encode(record))


def _connect():
    from pymongo import MongoClient

    hosts = [h.strip() for h in os.environ["ANALYZER_STOREDOC_HOSTS"].split(",")]
    if not all(re.fullmatch(r"[a-zA-Z0-9.-]+:27018", h) for h in hosts):
        raise ContractError("invalid_storedoc_hosts")
    return MongoClient(
        hosts, username=os.environ["ANALYZER_STOREDOC_USER"],
        password=os.environ["ANALYZER_STOREDOC_PASSWORD"],
        authSource=os.environ["ANALYZER_STOREDOC_DATABASE"],
        tls=True, tlsCAFile=str(Path(__file__).with_name("RootCA.pem")),
        serverSelectionTimeoutMS=10000, connectTimeoutMS=7000, socketTimeoutMS=30000,
        w="majority",
    )


def parse_event(event):
    if not isinstance(event, dict) or set(event) - {"source_id", "mode"}:
        raise ContractError("invalid_event")
    source_id = event.get("source_id")
    if type(source_id) is not int or not 0 < source_id < 2**63:
        raise ContractError("invalid_source_id")
    mode = event.get("mode", "check")
    if mode not in ("check", "write", "reparse"):
        raise ContractError("invalid_mode")
    return source_id, mode


def parse_retry(event):
    """Only explicit manual batches may call the model."""
    pending = event["mode"] == "retry_pending"
    dry_run = pending and event.get("dry_run", True)
    allowed = {"mode", "retry_id", "source_ids"}
    if pending:
        allowed.add("dry_run")
    if type(dry_run) is not bool or set(event) - allowed:
        raise ContractError("invalid_retry_event")
    if not dry_run and set(event) != allowed:
        raise ContractError("invalid_retry_event")
    retry_id, ids = event.get("retry_id"), event.get("source_ids")
    if "retry_id" in event and (not isinstance(retry_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", retry_id)):
        raise ContractError("invalid_retry_id")
    limit = MAX_PENDING_SOURCES if pending else MAX_RETRY_SOURCES
    if "source_ids" in event and (not isinstance(ids, list) or not 1 <= len(ids) <= limit
            or any(type(i) is not int or not 0 < i < 2**63 for i in ids)
            or len(set(ids)) != len(ids)):
        raise ContractError("invalid_source_ids")
    return retry_id, ids, dry_run


def _pending_skip(ocr):
    """An old OCR timestamp alone cannot establish the age of a queue event."""
    if "analysis_retry_id" in ocr:
        return "already_attempted"
    if "analysis_claim" in ocr or "analysis_error" in ocr:
        return "busy_or_failed"
    event = ocr.get("analysis_event")
    if not isinstance(event, dict):
        return "no_event"
    if "pending" in event or "last_failure" in event:
        return "not_published"
    event_id = event.get("id")
    if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{24}", event_id):
        return "invalid_event_id"
    # Both OCR and backfill create these IDs with bson.ObjectId (UTC seconds).
    created = datetime.fromtimestamp(int(event_id[:8], 16), timezone.utc)
    if created > datetime.now(timezone.utc) - PENDING_MIN_AGE:
        return "recent_event"
    return None


def _retryable(saved):
    # Older YandexGPT records have no explicit analysis.status.
    return (isinstance(saved, dict) and saved.get("documents") == []
            and (saved.get("status") == "failed"
                 or (saved.get("status") is None and saved.get("completion_status") in
                     ("ALTERNATIVE_STATUS_CONTENT_FILTER", "ALTERNATIVE_STATUS_TRUNCATED_FINAL"))))


def parse_message(event):
    """Only accept one event from the configured queue. A message cannot select the mode."""
    queue = os.environ.get("ANALYZER_QUEUE_ARN", "").strip()
    if not queue:
        raise ContractError("queue_disabled")
    messages = event["messages"]
    if not isinstance(messages, list) or len(messages) != 1:
        raise ContractError("expected_single_message")
    try:
        message = messages[0]
        if message["event_metadata"]["event_type"] != YMQ_EVENT or message["details"]["queue_id"] != queue:
            raise ContractError("wrong_queue")
        body = message["details"]["message"]["body"]
        if not isinstance(body, str) or len(body) > 1024:
            raise ContractError("invalid_message")
        payload = json.loads(body)
        if not isinstance(payload, dict) or set(payload) != {"source_id", "event_id"}:
            raise ContractError("invalid_message")
        source_id = payload["source_id"]
        event_id = payload["event_id"]
        if type(source_id) is not int or not 0 < source_id < 2**63:
            raise ContractError("invalid_source_id")
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{24}", event_id):
            raise ContractError("invalid_event_id")
    except (TypeError, KeyError, json.JSONDecodeError):
        raise ContractError("invalid_message") from None
    return source_id, event_id


def analysis_state(ocr):
    """Report the current state without changing saved results or renewing a lease."""
    if "analysis" in ocr:
        return result_status(ocr["analysis"])
    if "analysis_claim" in ocr:
        claim = ocr["analysis_claim"]
        until = claim.get("until") if isinstance(claim, dict) else None
        # MongoClient returns naive UTC by default.
        if isinstance(until, datetime):
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until > datetime.now(timezone.utc):
                return "processing"
        return "failed"
    return "failed" if "analysis_error" in ocr else "pending"


def _ocr_snapshot(ocr):
    return {
        **{k: ocr[k] for k in ("_id", "model", "source_sha256", "recognized_at", "page_count")},
        "status": {"$exists": False}, "pages": {"$size": ocr["page_count"]},
    }


def _reparse(db, ocr, source):
    """Repair only empty results. No claim, queue operation or model request."""
    source_id = ocr["_id"]
    saved = ocr["analysis"]
    summary = {"source_id": source_id, "written": 0, "tokens": 0}
    if "analysis_claim" in ocr:
        return {**summary, "result": "busy_or_changed"}
    if not isinstance(saved, dict) or not isinstance(saved.get("raw_response"), str):
        return {**summary, "result": "no_saved_response"}
    if saved.get("documents", []) != [] or saved.get("status") not in (None, "failed"):
        return {**summary, "result": "already_analyzed", "analysis_status": analysis_state(ocr)}
    unchanged = {**summary, "result": "not_recoverable", "analysis_status": "failed"}
    if saved.get("completion_status") not in ("stop", "ALTERNATIVE_STATUS_FINAL"):
        return unchanged
    pages = ocr.get("pages")
    if (not isinstance(pages, list) or not pages or type(ocr.get("page_count")) is not int
            or len(pages) != ocr["page_count"]):
        raise ContractError("page_count_mismatch")
    docs = build_analysis(source_id, decode_answer(saved["raw_response"]), pages)["documents"]
    if not docs:
        return unchanged
    repaired = {**saved, "documents": docs, "status": "completed"}
    if _bson_size({**ocr, "analysis": repaired}) > BSON_LIMIT:
        raise ContractError("analysis_too_large")
    if not db.sources.find_one(source, {"_id": 1}):
        return {**summary, "result": "source_changed"}
    # Compare the complete prior answer, including its raw text and any existing metadata.
    result = db.ocr_results.update_one(
        {**_ocr_snapshot(ocr), "analysis": {"$eq": saved}, "analysis_claim": {"$exists": False}},
        {"$set": {"analysis.documents": docs, "analysis.status": "completed"}},
        upsert=False,
    )
    if result.matched_count != 1:
        return {**summary, "result": "snapshot_changed"}
    return {**summary, "result": "reparsed", "written": 1, "documents": len(docs),
            "analysis_status": "completed"}


def run_one(db, source_id, mode, context, *, event_id=None, retry_id=None):
    """Check first, then optionally issue one paid call and one conditional update."""
    summary = {"source_id": source_id, "written": 0}
    ocr = db.ocr_results.find_one({"_id": source_id})
    if not ocr or "status" in ocr or ocr.get("model") != "page":
        return {**summary, "result": "ocr_not_ready"}
    retry = mode == "retry_failed"
    pending = mode == "retry_pending"
    if pending and (event_id is not None or not retry_id):
        raise ContractError("invalid_retry_event")
    if retry:
        if event_id is not None or not retry_id:
            raise ContractError("invalid_retry_event")
        previous = ocr.get("analysis")
        if not _retryable(previous):
            return {**summary, "result": "not_retryable"}
        if ocr.get("analysis_retry_id") == retry_id:
            return {**summary, "result": "already_attempted"}
        if "analysis_event" in ocr:
            return {**summary, "result": "busy_or_changed"}
        # Only the in-memory input loses analysis. The old reply stays in StoreDoc.
        ocr = ocr.copy()
        del ocr["analysis"]
    elif mode == "reparse":
        if event_id is not None:
            raise ContractError("invalid_mode")
        if "analysis" not in ocr:
            return {**summary, "result": "no_saved_response", "tokens": 0,
                    "analysis_status": analysis_state(ocr)}
    elif "analysis" in ocr:
        return {**summary, "result": "already_analyzed", "analysis_status": analysis_state(ocr)}
    if pending:
        reason = _pending_skip(ocr)
        if reason:
            return {**summary, "result": reason}
        event_id = ocr["analysis_event"]["id"]
    if event_id is not None and (ocr.get("analysis_event") or {}).get("id") != event_id:
        return {**summary, "result": "obsolete_event"}
    digest = ocr.get("source_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ContractError("missing_source_hash")
    if not isinstance(ocr.get("recognized_at"), datetime):
        raise ContractError("missing_ocr_timestamp")
    source = {"_id": source_id, "file.sha256": digest}
    if not db.sources.find_one(source, {"_id": 1}):
        return {**summary, "result": "source_mismatch"}

    if mode == "reparse":
        return _reparse(db, ocr, source)

    try:
        pages = prepare_pages(ocr)
    except ContractError as exc:
        if pending and exc.code == "no_readable_text":
            return {**summary, "result": exc.code}
        raise
    if mode == "check":
        return {**summary, "result": "ready", "analysis_status": analysis_state(ocr), "pages": len(pages),
                "characters": sum(len(p["text"]) for p in pages)}
    if mode != "write" and not (retry or pending):
        raise ContractError("invalid_mode")
    token = (getattr(context, "token", None) or {}).get("access_token")
    folder = getattr(context, "function_folder_id", None)
    if not token or not folder:
        raise ContractError("missing_function_identity")

    # Manual and triggered writes share a lease. An interrupted worker cannot publish
    # after its lease was taken over, even if the underlying OCR is unchanged.
    snapshot = {**_ocr_snapshot(ocr), "analysis": {"$exists": False}}
    if event_id is not None:
        snapshot["analysis_event.id"] = event_id
    now = datetime.now(timezone.utc)
    claim = {"id": secrets.token_hex(12), "until": now + CLAIM_DURATION}
    reservation = {"analysis_claim": claim}
    if retry:
        snapshot.update(analysis={"$eq": previous}, analysis_event={"$exists": False})
    if pending:
        snapshot.update({"analysis_event.pending": {"$exists": False},
                         "analysis_event.last_failure": {"$exists": False},
                         "analysis_error": {"$exists": False}})
    if retry or pending:
        reservation["analysis_retry_id"] = retry_id
    if pending:
        # A concurrent queue delivery, even one that just failed, takes precedence.
        acquire = {**snapshot, "analysis_claim": {"$exists": False}, "analysis_retry_id": {"$exists": False}}
    else:
        acquire = {**snapshot, "$or": [{"analysis_claim": {"$exists": False}}, {"analysis_claim.until": {"$lte": now}}]}
    if retry:
        # Even if the worker times out after payment, replaying this batch skips this ID.
        acquire["analysis_retry_id"] = {"$ne": retry_id}
    acquired = db.ocr_results.find_one_and_update(
        acquire, {"$set": reservation}, projection={"_id": 1}, upsert=False,
    )
    if acquired is None:
        return {**summary, "result": "busy_or_changed"}

    owner = {"_id": source_id, "analysis_claim.id": claim["id"]}
    error_code = None
    try:
        analysis, usage = analyze(ocr, folder, iam_token=token)
        summary.update(tokens=usage["totalTokens"], documents=len(analysis["documents"]))
        clear = {"analysis_claim": "", "analysis_event": "", "analysis_error": ""}
        if retry and (analysis["status"] != "completed" or not analysis["documents"]):
            return {**summary, "result": "previous_kept"}
        if retry or pending:
            snapshot["analysis_retry_id"] = retry_id
        if retry or pending or "analysis_retry_id" in ocr:
            clear["analysis_retry_id"] = ""
        final = {**ocr, "analysis": analysis}
        for field in clear:
            final.pop(field, None)
        if _bson_size(final) > BSON_LIMIT:
            raise ContractError("analysis_too_large")
        if not db.sources.find_one(source, {"_id": 1}):
            return {**summary, "result": "source_changed"}
        updated = db.ocr_results.update_one(
            {**snapshot, **owner},
            {"$set": {"analysis": analysis}, "$unset": clear},
            upsert=False,
        )
        if updated.matched_count != 1:
            return {**summary, "result": "snapshot_changed"}
        summary.update(written=1, result="written", analysis_status=analysis["status"],
                       reasoning_tokens=usage["reasoningTokens"])
        return summary
    except ContractError as exc:
        # Our contract codes never contain OCR, model output, credentials or URLs.
        error_code = exc.code
        raise
    except Exception:
        error_code = "analysis_exception"
        raise
    finally:
        if not summary["written"]:
            # The guard also protects another worker after an ambiguous write timeout.
            cleanup = {"$unset": {"analysis_claim": ""}}
            if error_code and not retry:
                cleanup["$set"] = {"analysis_error": error_code}
            db.ocr_results.update_one(owner, cleanup, upsert=False)


def preview_pending(db, ids, started):
    """Read only metadata. The paid path checks the full OCR again before taking a lease."""
    report = {"mode": "retry_pending", "dry_run": True, "eligible": 0, "eligible_pages": 0,
              "source_ids": [], "skipped": {}, "truncated": False}
    query = {"model": "page", "status": {"$exists": False}, "analysis": {"$exists": False},
             "analysis_event.id": {"$exists": True}, "analysis_event.pending": {"$exists": False},
             "analysis_claim": {"$exists": False}, "analysis_error": {"$exists": False},
             "analysis_retry_id": {"$exists": False}}
    if ids is not None:
        query["_id"] = {"$in": ids}
        report["skipped"] = {str(sid): "not_pending" for sid in ids}
    rows = iter(db.ocr_results.aggregate([
        {"$match": query}, {"$sort": {"_id": 1}},
        {"$project": {"analysis_event": 1, "source_sha256": 1, "recognized_at": 1, "page_count": 1,
                      "actual": {"$cond": [{"$isArray": "$pages"}, {"$size": "$pages"}, -1]}}},
    ], maxTimeMS=30000))
    while batch := list(islice(rows, MAX_PENDING_SOURCES)):
        if report["eligible"] == MAX_PENDING_SOURCES or time.monotonic() - started >= RETRY_START_WINDOW:
            report["truncated"] = True
            break
        keys = [r["_id"] for r in batch]
        # Match the backfill filter without fetching text or per-word coordinates.
        readable = {r["_id"] for r in db.ocr_results.find(
            {"_id": {"$in": keys}, "$or": [{field: {"$regex": r"\S"}} for field in TEXT_FIELDS]},
            {"_id": 1})}
        hashes = {s["_id"]: s["file"].get("sha256") for s in
                  db.sources.find({"_id": {"$in": keys}}, {"file.sha256": 1}) if isinstance(s.get("file"), dict)}
        for row in batch:
            if report["eligible"] == MAX_PENDING_SOURCES:
                report["truncated"] = True
                return report
            sid, count, digest = row["_id"], row.get("page_count"), row.get("source_sha256")
            if not isinstance(sid, int) or isinstance(sid, bool) or not 0 < sid < 2**63:
                continue
            reason = _pending_skip(row)
            if not reason:
                if (type(count) is not int or count < 1 or row["actual"] != count
                        or not isinstance(row.get("recognized_at"), datetime)
                        or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                    reason = "incomplete_ocr"
                elif hashes.get(sid) != digest:
                    reason = "source_mismatch"
                elif sid not in readable:
                    reason = "no_readable_text"
            if reason:
                report["skipped"][str(sid)] = reason
                continue
            report["skipped"].pop(str(sid), None)
            report["source_ids"].append(int(sid))
            report["eligible"] += 1
            report["eligible_pages"] += count
    return report


def retry_batch(db, ids, retry_id, context, started, *, mode="retry_failed"):
    """Run sequentially so that a manual batch does not fan out into concurrent paid calls."""
    report = {"mode": mode, "selected": len(ids), "written": 0, "documents": 0,
              "tokens": 0, "written_ids": [], "skipped": {}, "failed": {}, "remaining": []}
    pending = mode == "retry_pending"
    if pending:
        report.update(dry_run=False, completed=0)
    for index, source_id in enumerate(ids):
        if time.monotonic() - started >= RETRY_START_WINDOW:
            report["remaining"] = ids[index:]
            break
        try:
            row = run_one(db, source_id, mode, context, retry_id=retry_id)
        except ContractError as exc:
            report["failed"][str(source_id)] = exc.code
            # The cost of a failed call can be unknown. Stop on shared service failures.
            if exc.code.startswith(("http_", "network_error_")) or exc.code == "missing_function_identity":
                report["tokens"] = None
                report["remaining"] = ids[index+1:]
                break
            continue
        if report["tokens"] is not None and "tokens" in row:
            report["tokens"] = report["tokens"] + row["tokens"] if row["tokens"] is not None else None
        if row["written"]:
            report["written"] += 1
            report["written_ids"].append(source_id)
            if pending:
                # Preserve even an unusable raw answer, but never count it as a success.
                if row["analysis_status"] != "completed":
                    report["failed"][str(source_id)] = "analysis_failed"
                    continue
                report["completed"] += 1
            report["documents"] += row["documents"]
        elif (pending and "tokens" not in row) or row["result"] in ("already_attempted", "not_retryable"):
            report["skipped"][str(source_id)] = row["result"]
        else:
            report["failed"][str(source_id)] = row["result"]
    return report


def _parse_untyped(event):
    dry_run = event.get("dry_run", True)
    ids = event.get("source_ids")
    if type(dry_run) is not bool or set(event) - {"mode", "dry_run", "source_ids"}:
        raise ContractError("invalid_retry_event")
    if "source_ids" in event or not dry_run:
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 50
                or any(type(i) is not int or not 0 < i < 2**63 for i in ids) or len(set(ids)) != len(ids)):
            raise ContractError("invalid_source_ids")
    return ids, dry_run


def _type_input(db, ocr):
    if not ocr:
        raise ContractError("not_found")
    targets, empty = select_targets(ocr)
    digest = ocr.get("source_sha256")
    if (type(ocr["_id"]) is not int or not 0 < ocr["_id"] < 2**63
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not isinstance(ocr.get("recognized_at"), datetime)):
        raise ContractError("invalid_ocr_metadata")
    source = {"_id": ocr["_id"], "file.sha256": digest}
    if targets and not db.sources.find_one(source, {"_id": 1}):
        raise ContractError("source_mismatch")
    return targets, empty, source


def preview_untyped(db, ids, started):
    report = {"mode": "retry_untyped", "dry_run": True, "eligible": 0, "eligible_documents": 0,
              "eligible_pages": 0, "no_readable_text": 0, "source_ids": [], "skipped": {}, "truncated": False}
    query = {"analysis.documents": {"$elemMatch": {"type": {"$in": [None, "other"]}}},
             "analysis_type_retry": {"$exists": False}}
    if ids is not None:
        query = {"_id": {"$in": ids}}
        report["skipped"] = {str(sid): "not_found" for sid in ids}
    for ocr in db.ocr_results.find(query):
        if report["eligible"] >= 50 or time.monotonic() - started >= RETRY_START_WINDOW:
            report["truncated"] = True
            break
        sid = ocr["_id"]
        try:
            targets, empty, _ = _type_input(db, ocr)
        except ContractError as exc:
            report["skipped"][str(sid)] = exc.code
            continue
        report["no_readable_text"] += empty
        if not targets:
            report["skipped"][str(sid)] = "no_readable_text" if empty else "already_typed"
            continue
        report["skipped"].pop(str(sid), None)
        report["source_ids"].append(sid)
        report["eligible"] += 1
        report["eligible_documents"] += len(targets)
        report["eligible_pages"] += sum(len(t["pages"]) for t in targets)
    report["source_ids"].sort()
    return report


def _classify_one(db, ocr, source, targets, folder, token):
    # Mark before the paid request. A timed-out call may have been billed.
    snapshot = {**_ocr_snapshot(ocr), "analysis": {"$eq": ocr["analysis"]},
                "analysis_event": {"$exists": False}}
    now = datetime.now(timezone.utc)
    claim = {"id": secrets.token_hex(12), "until": now + CLAIM_DURATION}
    attempt = {"status": "started", "started_at": now, "model": MODEL,
               "ids": [target["id"] for target in targets]}
    acquired = db.ocr_results.find_one_and_update(
        {**snapshot, "analysis_claim": {"$exists": False}, "analysis_type_retry": {"$exists": False}},
        {"$set": {"analysis_claim": claim, "analysis_type_retry": attempt}}, projection={"_id": 1}, upsert=False)
    if acquired is None:
        raise ContractError("busy_or_changed")

    owner = {"_id": ocr["_id"], "analysis_claim.id": claim["id"], "analysis_type_retry.status": "started"}
    error = "analysis_exception"
    try:
        response = classify(folder, token, targets)
        docs, previous = update_types(ocr, targets, response)
        status = "failed" if docs is None else "completed"
        record = {**attempt, **response, "status": status, "previous": previous}
        changes = {"analysis_type_retry": record}
        final = {**ocr, **changes}
        if previous:
            changes["analysis.documents"] = docs
            final["analysis"] = {**ocr["analysis"], "documents": docs}
        if _bson_size(final) > BSON_LIMIT:
            raise ContractError("analysis_too_large")
        if not db.sources.find_one(source, {"_id": 1}):
            raise ContractError("source_changed")
        updated = db.ocr_results.update_one({**snapshot, **owner},
            {"$set": changes, "$unset": {"analysis_claim": ""}}, upsert=False)
        if updated.matched_count != 1:
            raise ContractError("snapshot_changed")
        error = None
        return status, len(previous), response["usage"]["totalTokens"]
    except ContractError as exc:
        error = exc.code
        raise
    finally:
        if error:
            db.ocr_results.update_one(owner, {"$unset": {"analysis_claim": ""},
                "$set": {"analysis_type_retry.status": "failed", "analysis_type_retry.error": error}}, upsert=False)


def retry_untyped(db, ids, context, started):
    token = (getattr(context, "token", None) or {}).get("access_token")
    folder = getattr(context, "function_folder_id", None)
    if not token or not folder:
        raise ContractError("missing_function_identity")
    report = {"mode": "retry_untyped", "dry_run": False, "selected": len(ids), "written": 0,
              "reclassified": 0, "unchanged": 0, "no_readable_text": 0, "tokens": 0,
              "written_ids": [], "skipped": {}, "failed": {}, "remaining": []}
    for i, sid in enumerate(ids):
        if time.monotonic() - started >= RETRY_START_WINDOW:
            report["remaining"] = ids[i:]
            break
        ocr = db.ocr_results.find_one({"_id": sid})
        try:
            targets, empty, source = _type_input(db, ocr)
        except ContractError as exc:
            report["skipped"][str(sid)] = exc.code
            continue
        report["no_readable_text"] += empty
        if not targets:
            report["skipped"][str(sid)] = "no_readable_text" if empty else "already_typed"
            continue
        try:
            status, count, tokens = _classify_one(db, ocr, source, targets, folder, token)
        except ContractError as exc:
            if exc.code == "busy_or_changed":
                report["skipped"][str(sid)] = exc.code
                continue
            report["failed"][str(sid)] = exc.code
            report["tokens"] = None
            if exc.code.startswith(("http_", "network_error_")) or exc.code == "invalid_credential":
                report["remaining"] = ids[i+1:]
                break
            continue
        if report["tokens"] is not None:
            report["tokens"] = report["tokens"] + tokens if tokens is not None else None
        if status != "completed":
            report["failed"][str(sid)] = "unusable_reply"
            continue
        report["unchanged"] += len(targets) - count
        if count:
            report["written"] += 1
            report["written_ids"].append(sid)
            report["reclassified"] += count
    return report


def handler(event, context):
    try:
        if isinstance(event, dict) and event.get("mode") == "retry_untyped":
            ids, dry_run = _parse_untyped(event)
            started = time.monotonic()
            with _connect() as client:
                db = client[os.environ["ANALYZER_STOREDOC_DATABASE"]]
                if dry_run:
                    return preview_untyped(db, ids, started)
                return retry_untyped(db, ids, context, started)
        if isinstance(event, dict) and event.get("mode") in ("retry_failed", "retry_pending"):
            retry_id, ids, dry_run = parse_retry(event)
            started = time.monotonic()
            with _connect() as client:
                db = client[os.environ["ANALYZER_STOREDOC_DATABASE"]]
                if dry_run:
                    return preview_pending(db, ids, started)
                return retry_batch(db, ids, retry_id, context, started, mode=event["mode"])
        event_id = None
        if isinstance(event, dict) and "messages" in event:
            source_id, event_id = parse_message(event)
            mode = "write"
        else:
            source_id, mode = parse_event(event)
        with _connect() as client:
            result = run_one(client[os.environ["ANALYZER_STOREDOC_DATABASE"]], source_id, mode, context,
                             event_id=event_id)
        if event_id is not None:
            # Successful returns acknowledge YMQ messages. Retry unexpected states via the queue.
            if result["result"] not in ("written", "already_analyzed", "obsolete_event"):
                raise ContractError(result["result"])
            print(json.dumps(result), flush=True)
        return result
    except ContractError as error:
        raise RuntimeError(f"Document Analyzer failed ({error.code})") from None
    except Exception as error:
        # Database exceptions can include a server reply, URI or a document fragment.
        raise RuntimeError(f"Document Analyzer failed ({type(error).__name__})") from None
