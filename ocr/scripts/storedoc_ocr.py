"""Recognize original files from Object Storage and publish complete OCR results."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import re
import time
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pypdfium2
from bson import BSON, ObjectId
from PIL import Image
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from pymongo.write_concern import WriteConcern

from analysis_queue import queue_diagnostics, send_event
from source_queue import PROBE, parse_trigger, source_queue_name
from yandex_credentials import configured_credentials
from yandex_ocr import MAX_FILE_SIZE, MAX_IMAGE_PIXELS, MAX_PAGES, VisionOCR


FORMATS = {"application/pdf": "PDF", "image/jpeg": "JPEG", "image/png": "PNG"}
BSON_LIMIT = 16 * 1024 * 1024
MODEL = "page"
BUILD = "ocr-ymq-v5"
PUBLISH_BATCH = 5
PROCESSING_TIMEOUT = timedelta(minutes=15)
RETRY_DELAY = timedelta(hours=1)


def read_original(storage, file):
    size = file["size_bytes"]
    if not 0 < size <= MAX_FILE_SIZE:
        raise ValueError("Файл выходит за пределы лимита Vision OCR")
    params = {"Bucket": file["bucket"], "Key": file["object_key"]}
    if file.get("version_id") not in (None, "", "null"):
        params["VersionId"] = file["version_id"]
    with storage.get_object(**params)["Body"] as stream:
        content = stream.read(size + 1)
    if len(content) != size or hashlib.sha256(content).hexdigest() != file["sha256"]:
        raise ValueError("Оригинал не совпадает с метаданными приёмщика")
    return content


def count_pages(content, mime):
    if mime == "PDF":
        with pypdfium2.PdfDocument(content) as pdf:
            if not 1 <= len(pdf) <= MAX_PAGES:
                raise ValueError("PDF выходит за пределы лимита страниц")
            return len(pdf)
    with Image.open(BytesIO(content)) as image:
        if image.format != mime or image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("Формат или размер изображения не поддерживается")
    return 1


def can_claim(now, manual=False):
    """Match an existing result only when it is safe to take over."""
    return {"$or": [
        {"status": {"$exists": False}, "model": {"$ne": MODEL}},
        {"status": "processing", "until": {"$lte": now}},
        {"status": "deferred"} if manual else {"status": "deferred", "until": {"$lte": now}},
    ]}


def claim_source(results, source, manual=False):
    now = datetime.now(timezone.utc)
    identity = {"_id": source["_id"], "source_sha256": source["file"]["sha256"]}
    owner = {"status": "processing", "claim_id": ObjectId()}
    try:
        # A concurrent winner makes the filter fail and the unique _id rejects the insert.
        results.update_one(
            {**identity, **can_claim(now, manual)},
            {"$set": {**owner, "until": now + PROCESSING_TIMEOUT}},
            upsert=True,
        )
    except DuplicateKeyError:
        current = results.find_one({"_id": source["_id"]}, {"source_sha256": 1})
        if current is None:
            raise
        if current.get("source_sha256") != identity["source_sha256"]:
            raise ValueError("У существующего результата другой SHA-256 оригинала") from None
        return None
    return {**identity, **owner}


def find_reusable_result(results, source_id, sha256, page_count):
    # Both lookups use existing indexes: sources.file.sha256 and ocr_results._id.
    other_ids = results.database.sources.distinct(
        "_id", {"file.sha256": sha256, "_id": {"$ne": source_id}},
    )
    if not other_ids:
        return None, False

    same_file = {"_id": {"$in": other_ids}, "source_sha256": sha256}
    # Check busy workers first so a result published between reads is still found.
    # For simultaneous identical attachments only the lowest active ID waits.
    # Higher IDs can then defer, leaving one worker to proceed. A still-active
    # owner might already be calling Vision, so never ignore a live claim.
    for delay in (0, 0.5, 1.5, 3):
        if delay:
            time.sleep(delay)
        busy = results.find_one(
            {**same_file, "status": "processing", "until": {"$gt": datetime.now(timezone.utc)}},
            {"_id": 1}, sort=[("_id", 1)],
        )
        if busy is None or busy["_id"] < source_id:
            break
    ready = {
        **same_file, "model": MODEL, "status": {"$exists": False},
        "page_count": page_count, "pages": {"$size": page_count},
        "recognized_at": {"$type": "date"},
    }
    with results.find(ready, {"pages": 1, "recognized_at": 1}).batch_size(1) as matches:
        for record in matches:
            if all(isinstance(page, dict) and page for page in record["pages"]):
                return record, False
    return None, busy is not None


def build_result(storage, vision, results, source):
    source_id = source["_id"]
    file = source["file"]
    content = read_original(storage, file)
    mime = FORMATS[file["mime_type"]]
    page_count = count_pages(content, mime)
    cached, busy = find_reusable_result(results, source_id, file["sha256"], page_count)
    if busy:
        return None, None
    if cached is not None:
        pages = cached["pages"]
        recognized_at = cached["recognized_at"]
    else:
        pages = vision.recognize(content, file["mime_type"], page_count, ["*"], model=MODEL,
                                 force_async=mime == "PDF")
        recognized_at = datetime.now(timezone.utc)
    if len(pages) != page_count:
        raise ValueError("Vision OCR вернул неполный результат")
    record = {
        "_id": source_id,
        "source_sha256": file["sha256"],
        "recognized_at": recognized_at,
        "model": MODEL,
        "page_count": page_count,
        "pages": pages,
    }
    return record, cached["_id"] if cached is not None else None


def defer_source(results, owner, delay):
    # A late error cannot affect a new owner or an already committed result.
    results.update_one(owner, {
        "$set": {"status": "deferred", "until": datetime.now(timezone.utc) + delay},
        "$unset": {"claim_id": ""},
    })


def recognize_source(storage, vision, results, source, *, manual=False, enqueue=False):
    owner = claim_source(results, source, manual)
    if owner is None:
        return "skipped"
    try:
        record, reused_from = build_result(storage, vision, results, source)
        if record is None:
            defer_source(results, owner, timedelta(minutes=1))
            return "skipped"
        if enqueue:
            # One atomic replacement publishes the OCR and the intent to notify its consumer.
            record["analysis_event"] = {"id": str(owner["claim_id"]), "pending": True}
        if len(BSON.encode(record)) > BSON_LIMIT:
            raise ValueError("Результат не помещается в одну запись StoreDoc")
        if results.replace_one(owner, record).matched_count != 1:
            raise RuntimeError("Источник уже перешёл другому обработчику")
    except Exception:
        defer_source(results, owner, RETRY_DELAY)
        raise
    if reused_from is not None:
        print(f"{source['_id']} reused OCR from {reused_from}", flush=True)
        return "reused"
    return "written"


def publish_pending(results, summary, source_id=None, *, expected_event=None):
    """Retry pending notifications without re-reading files or invoking Vision."""
    query = {
        "model": MODEL, "status": {"$exists": False}, "analysis_event.pending": True,
        "analysis": {"$exists": False},
    }
    if source_id is not None:
        query["_id"] = source_id
    if expected_event is not None:
        query["analysis_event.id"] = expected_event
    # New events and the oldest failures go first. A bad item cannot block later records.
    rows = results.find(query, {"analysis_event.id": 1}).sort(
        [("analysis_event.last_failure", 1), ("_id", 1)]
    ).limit(PUBLISH_BATCH)
    for row in rows:
        number = row["_id"]
        event_id = row["analysis_event"]["id"]
        match = {"_id": number, "analysis_event.id": event_id, "analysis_event.pending": True}
        try:
            send_event(number, event_id)
        except Exception as exc:
            summary["queue_failed"] = summary.get("queue_failed", 0) + 1
            # Never log a server payload, signed headers or the contents of an exception.
            http = re.fullmatch(r"YMQ SendMessage HTTP ([1-5][0-9]{2})", str(exc))
            summary["queue_error"] = f"HTTP {http[1]}" if http else type(exc).__name__
            print(f"{number} queue_failed ({summary['queue_error']})", flush=True)
            results.update_one(match, {"$set": {"analysis_event.last_failure": datetime.now(timezone.utc)}})
        else:
            results.update_one(match, {"$unset": {"analysis_event.pending": "", "analysis_event.last_failure": ""}})
            summary["queued"] = summary.get("queued", 0) + 1
            print(f"{number} queued", flush=True)


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Ожидается положительное число")
    return number


class CloudStorage:
    def __init__(self, token):
        if not token:
            raise ValueError("Cloud Functions не передала IAM-токен сервисного аккаунта")
        self.token = token

    def get_object(self, *, Bucket, Key, VersionId=None):
        path = quote(Bucket, safe="") + "/" + quote(Key, safe="/")
        query = "?" + urlencode({"versionId": VersionId}) if VersionId else ""
        request = Request(f"https://storage.yandexcloud.net/{path}{query}",
                          headers={"Authorization": f"Bearer {self.token}"})
        return {"Body": urlopen(request, timeout=60)}


def failure_details(error):
    # Only report known stage names and numeric codes, never raw service responses.
    stages = {"read_original": "original", "get_object": "object_storage",
              "count_pages": "page_count", "recognize": "vision",
              "submit": "vision_submit", "get_pages": "vision_result"}
    stage = "storedoc"
    trace = error.__traceback__
    while trace:
        frame = trace.tb_frame
        if frame.f_globals.get("__name__") in (__name__, "yandex_ocr"):
            stage = stages.get(frame.f_code.co_name, stage)
        trace = trace.tb_next
    code = getattr(error, "code", None)
    if stage.startswith("vision"):
        match = re.match(r"Vision OCR — (.+?): HTTP ([0-9]{3})$", str(error))
        if match:
            code = int(match[2])
            if match[1] == "проверка статуса операции":
                stage = "vision_status"
    detail = f"{stage} ({type(error).__name__})"
    return f"{detail} code={code}" if isinstance(code, int) else detail


def select_sources(database, source_id, limit):
    query = {"file.mime_type": {"$in": list(FORMATS)}}
    if source_id is not None:
        query["_id"] = source_id
        return database.sources.find(query, {"file": 1})

    query["file.size_bytes"] = {"$gt": 0, "$lte": MAX_FILE_SIZE}
    # Match by indexed source ID and keep OCR pages out of the joined document.
    return database.sources.aggregate([
        {"$match": query},
        {"$sort": {"_id": 1}},
        {"$project": {"file": 1}},
        {"$lookup": {
            "from": "ocr_results",
            "localField": "_id",
            "foreignField": "_id",
            "let": {"sha": "$file.sha256"},
            "pipeline": [
                # Exclude conflicts, completed results and unavailable sources before limiting.
                {"$match": {"$or": [
                    {"$expr": {"$ne": ["$source_sha256", "$$sha"]}},
                    {"$nor": [can_claim(datetime.now(timezone.utc))]},
                ]}},
                {"$project": {"_id": 1}},
            ],
            "as": "current_ocr",
        }},
        {"$match": {"current_ocr.0": {"$exists": False}}},
        {"$limit": limit},
        {"$project": {"file": 1}},
    ])


@contextmanager
def storedoc_database():
    hosts = [host.strip() for host in os.environ["OCR_STOREDOC_HOSTS"].split(",")]
    if not all(re.fullmatch(r"[a-zA-Z0-9.-]+:27018", host) for host in hosts):
        raise ValueError("OCR_STOREDOC_HOSTS должен содержать имена хостов с портом 27018")
    database_name = os.environ["OCR_STOREDOC_DATABASE"]
    with MongoClient(
        hosts,
        username=os.environ["OCR_STOREDOC_USER"],
        password=os.environ["OCR_STOREDOC_PASSWORD"],
        authSource=database_name,
        tls=True,
        tlsCAFile=os.environ.get("OCR_STOREDOC_CA_FILE", str(Path(__file__).with_name("RootCA.pem"))),
        serverSelectionTimeoutMS=10000,
    ) as client:
        yield client.get_database(database_name, write_concern=WriteConcern("majority"))


def publish_analysis(database, source_id, summary, *, expected=None):
    """Attach an event to one complete, unprocessed OCR result on explicit request."""
    results = database.ocr_results
    ocr = results.find_one(
        {"_id": source_id, "model": MODEL, "status": {"$exists": False}},
        {"source_sha256": 1, "recognized_at": 1, "page_count": 1, "analysis": 1,
         "analysis_event": 1, "analysis_claim": 1},
    )
    if not ocr:
        return "ocr_not_ready"
    if "analysis" in ocr:
        return "already_analyzed"
    if "analysis_claim" in ocr:
        return "analysis_claimed"
    if "analysis_event" in ocr:
        return "event_exists"
    count = ocr.get("page_count")
    digest = ocr.get("source_sha256")
    if (type(count) is not int or count < 1 or not isinstance(ocr.get("recognized_at"), datetime)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        return "ocr_not_ready"
    if expected is not None and (digest, ocr["recognized_at"], count) != expected:
        return "snapshot_changed"
    if not database.sources.find_one({"_id": source_id, "file.sha256": digest}, {"_id": 1}):
        return "source_mismatch"

    # A timer or a simultaneous manual request must not replace an existing event.
    snapshot = {
        "_id": source_id, "source_sha256": digest, "recognized_at": ocr["recognized_at"],
        "model": MODEL, "page_count": count, "pages": {"$size": count}, "status": {"$exists": False},
        "analysis": {"$exists": False}, "analysis_claim": {"$exists": False},
        "analysis_event": {"$exists": False},
    }
    event_id = str(ObjectId())
    inserted = results.update_one(
        snapshot, {"$set": {"analysis_event": {"id": event_id, "pending": True}}}, upsert=False,
    )
    if inserted.matched_count != 1:
        return "incomplete_or_changed"
    publish_pending(results, summary, source_id, expected_event=event_id)
    if summary["queue_failed"]:
        return "queue_failed"
    return "queued" if summary["queued"] else "event_changed"


def completed_or_excluded(results, source):
    """Do not acknowledge a busy or deferred job as a successful duplicate."""
    key = {"_id": source["_id"], "source_sha256": source["file"]["sha256"]}
    row = results.find_one(key, {"model": 1, "status": 1, "page_count": 1})
    if not row:
        return False
    if row.get("status") == "damaged_duplicate":
        return True
    count = row.get("page_count")
    return (row.get("model") == MODEL and "status" not in row and type(count) is int and count > 0
            and results.find_one({**key, "model": MODEL, "status": {"$exists": False},
                                  "page_count": count, "pages": {"$size": count},
                                  "recognized_at": {"$type": "date"}}, {"_id": 1}) is not None)


def run(storage, source_id=None, limit=1, *, from_queue=False):
    if from_queue and (type(source_id) is not int or source_id <= 0):
        raise ValueError("invalid_queued_source")
    credentials = configured_credentials()
    if not credentials:
        raise ValueError("Настройте учётные данные Yandex Vision OCR")
    vision = VisionOCR(*credentials)
    summary = {"written": 0, "skipped": 0, "failed": 0, "source_found": False}
    with storedoc_database() as database:
        results = database.ocr_results
        enqueue = bool(os.environ.get("OCR_ANALYZER_QUEUE_URL", "").strip())
        for source in select_sources(database, source_id, limit):
            summary["source_found"] = True
            try:
                if from_queue:
                    size = source["file"].get("size_bytes")
                    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_FILE_SIZE:
                        raise ValueError("invalid_file_size")
                status = recognize_source(storage, vision, results, source, manual=source_id is not None,
                                          enqueue=enqueue)
                if from_queue and status == "skipped" and not completed_or_excluded(results, source):
                    summary["last_error"] = f"{source_id} source_not_finished"
                    summary["failed"] += 1
                    break
            except Exception as error:
                status = "failed"
                summary["last_error"] = f"{source['_id']} failed at {failure_details(error)}"
                print(summary["last_error"], flush=True)
            else:
                if status == "reused":
                    summary["reused"] = summary.get("reused", 0) + 1
                    status = "written"
                else:
                    print(f"{source['_id']} {status}", flush=True)
            summary[status] += 1
            if summary["written"] + summary["failed"] >= limit:
                break
        if enqueue:
            publish_pending(results, summary, source_id)
    return summary


def handler(event, context):
    if event is None:
        event = {}
    if not isinstance(event, dict):
        raise ValueError("Ожидается JSON-объект или пустой запрос")
    from_queue = False
    if "messages" in event:
        target = parse_trigger(event)
        if target == PROBE:
            result = {"build": BUILD, "result": "ocr_queue_probe", "queue_name": source_queue_name(),
                      "analyzer_configured": queue_diagnostics()["queue_configured"]}
            print(json.dumps(result), flush=True)
            return result
        if target is not None:
            # A missing destination at cutover must not silently strand newly recognized files.
            if not queue_diagnostics()["queue_configured"]:
                raise RuntimeError("analyzer_queue_not_configured")
            from_queue = True
        event = {"source_id": target} if from_queue else {}
    source_id = event.get("source_id")
    if event.get("mode") == "backfill_analysis":
        from backfill_analysis import run_backfill

        if set(event) - {"mode", "limit", "dry_run"}:
            raise ValueError("unexpected_backfill_parameters")
        dry_run, limit = event.get("dry_run", True), event.get("limit")
        if type(dry_run) is not bool or ("limit" in event and (type(limit) is not int or limit < 1)):
            raise ValueError("invalid_backfill_parameters")
        if not dry_run:
            if limit is None:
                raise ValueError("backfill_requires_limit")
            config = queue_diagnostics()
            if not config["queue_configured"]:
                return {"build": BUILD, **config, "stopped": "queue_not_configured", "queued": 0}
        with storedoc_database() as database:
            report = run_backfill(database, dry_run=dry_run, limit=limit, publisher=publish_analysis)
        return {"build": BUILD, **report}
    if "mode" in event:
        if set(event) - {"mode", "source_id"}:
            raise ValueError("unexpected_queue_parameters")
        # A zero ID also prevents older handlers that ignore mode from starting a timer run.
        if event["mode"] == "check_queue" and ("source_id" not in event or
                (type(source_id) is int and source_id == 0)):
            return {"build": BUILD, **queue_diagnostics(), "source_queue_name": source_queue_name()}
        if event == {"mode": "flush_pending"}:
            config = queue_diagnostics()
            if not config["queue_configured"]:
                return {"build": BUILD, **config, "result": "queue_not_configured"}
            summary = {"build": BUILD, "queued": 0, "queue_failed": 0}
            with storedoc_database() as database:
                publish_pending(database.ocr_results, summary)
            return summary
        if (event["mode"] != "publish_analysis" or type(source_id) is not int
                or not 0 < source_id < 2**63):
            raise ValueError("invalid_queue_request")
        summary = {"build": BUILD, "source_id": source_id, "queued": 0, "queue_failed": 0}
        config = queue_diagnostics()
        if not config["queue_configured"]:
            return {**summary, **config, "result": "queue_not_configured"}
        with storedoc_database() as database:
            summary["result"] = publish_analysis(database, source_id, summary)
        return summary
    if event and (set(event) != {"source_id"} or type(source_id) is not int or not 0 < source_id < 2**63):
        raise ValueError("source_id должен быть положительным целым числом")
    storage = CloudStorage((getattr(context, "token", None) or {}).get("access_token"))
    if from_queue:
        summary = run(storage, source_id, from_queue=True)
        summary["source_id"] = source_id
    else:
        summary = run(storage, source_id)
    summary.update(build=BUILD, queue_enabled=bool(os.environ.get("OCR_ANALYZER_QUEUE_URL", "").strip()))
    summary.setdefault("queued", 0)
    summary.setdefault("queue_failed", 0)
    if (summary["failed"] or (source_id is not None and not summary["source_found"])
            or (from_queue and summary["queue_failed"])):
        raise RuntimeError(f"OCR invocation failed: {summary}")
    if from_queue:
        print(json.dumps(summary), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    batch = parser.add_mutually_exclusive_group(required=True)
    batch.add_argument("--source-id", type=positive_integer)
    batch.add_argument("--limit", type=positive_integer, help="Сколько новых источников обработать")
    args = parser.parse_args()
    import boto3
    from botocore.config import Config

    storage = boto3.client(
        "s3", endpoint_url="https://storage.yandexcloud.net", region_name="ru-central1",
        config=Config(s3={"addressing_style": "path"}, connect_timeout=10, read_timeout=60),
    )
    summary = run(storage, args.source_id, args.limit or 1)
    if args.source_id and not summary["source_found"]:
        print("Источник не найден или его формат не поддерживается")
        return 2
    return 2 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
