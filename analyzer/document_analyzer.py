"""Analyze one source, on demand or from a Yandex Message Queue trigger."""

import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from analyzer_core.ai_studio import analyze, prepare_pages, result_status
from analyzer_core.contract import ContractError

BSON_LIMIT = 16 * 1024 * 1024
CLAIM_DURATION = timedelta(minutes=4)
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
    if mode not in ("check", "write"):
        raise ContractError("invalid_mode")
    return source_id, mode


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


def run_one(db, source_id, mode, context, *, event_id=None):
    """Check first, then optionally issue one paid call and one conditional update."""
    summary = {"source_id": source_id, "written": 0}
    ocr = db.ocr_results.find_one({"_id": source_id})
    if not ocr or "status" in ocr or ocr.get("model") != "page":
        return {**summary, "result": "ocr_not_ready"}
    if "analysis" in ocr:
        return {**summary, "result": "already_analyzed", "analysis_status": analysis_state(ocr)}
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

    pages = prepare_pages(ocr)
    if mode == "check":
        return {**summary, "result": "ready", "analysis_status": analysis_state(ocr), "pages": len(pages),
                "characters": sum(len(p["text"]) for p in pages)}
    if mode != "write":
        raise ContractError("invalid_mode")
    token = (getattr(context, "token", None) or {}).get("access_token")
    folder = getattr(context, "function_folder_id", None)
    if not token or not folder:
        raise ContractError("missing_function_identity")

    # Manual and triggered writes share a lease. An interrupted worker cannot publish
    # after its lease was taken over, even if the underlying OCR is unchanged.
    snapshot = {k: ocr[k] for k in ("_id", "model", "source_sha256", "recognized_at", "page_count")}
    snapshot.update(status={"$exists": False}, analysis={"$exists": False},
                    pages={"$size": ocr["page_count"]})
    if event_id is not None:
        snapshot["analysis_event.id"] = event_id
    now = datetime.now(timezone.utc)
    claim = {"id": secrets.token_hex(12), "until": now + CLAIM_DURATION}
    acquired = db.ocr_results.find_one_and_update(
        {**snapshot, "$or": [{"analysis_claim": {"$exists": False}}, {"analysis_claim.until": {"$lte": now}}]},
        {"$set": {"analysis_claim": claim}}, projection={"_id": 1}, upsert=False,
    )
    if acquired is None:
        return {**summary, "result": "busy_or_changed"}

    owner = {"_id": source_id, "analysis_claim.id": claim["id"]}
    error_code = None
    try:
        analysis, usage = analyze(ocr, folder, iam_token=token)
        summary.update(tokens=usage["totalTokens"], documents=len(analysis["documents"]))
        final = {**ocr, "analysis": analysis}
        final.pop("analysis_claim", None)
        final.pop("analysis_event", None)
        final.pop("analysis_error", None)
        if _bson_size(final) > BSON_LIMIT:
            raise ContractError("analysis_too_large")
        if not db.sources.find_one(source, {"_id": 1}):
            return {**summary, "result": "source_changed"}
        updated = db.ocr_results.update_one(
            {**snapshot, **owner},
            {"$set": {"analysis": analysis},
             "$unset": {"analysis_claim": "", "analysis_event": "", "analysis_error": ""}},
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
            if error_code:
                cleanup["$set"] = {"analysis_error": error_code}
            db.ocr_results.update_one(owner, cleanup, upsert=False)


def handler(event, context):
    try:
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
