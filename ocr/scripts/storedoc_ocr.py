"""Recognize original files from Object Storage and publish complete OCR results."""

import argparse
import hashlib
import os
import re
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

from yandex_credentials import configured_credentials
from yandex_ocr import MAX_FILE_SIZE, MAX_IMAGE_PIXELS, MAX_PAGES, VisionOCR


FORMATS = {"application/pdf": "PDF", "image/jpeg": "JPEG", "image/png": "PNG"}
BSON_LIMIT = 16 * 1024 * 1024
MODEL = "page"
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
    busy = results.find_one(
        {**same_file, "status": "processing", "until": {"$gt": datetime.now(timezone.utc)}},
        {"_id": 1},
    )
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
    if len(BSON.encode(record)) > BSON_LIMIT:
        raise ValueError("Результат не помещается в одну запись StoreDoc")
    return record, cached["_id"] if cached is not None else None


def defer_source(results, owner, delay):
    # A late error cannot affect a new owner or an already committed result.
    results.update_one(owner, {
        "$set": {"status": "deferred", "until": datetime.now(timezone.utc) + delay},
        "$unset": {"claim_id": ""},
    })


def recognize_source(storage, vision, results, source, *, manual=False):
    owner = claim_source(results, source, manual)
    if owner is None:
        return "skipped"
    try:
        record, reused_from = build_result(storage, vision, results, source)
        if record is None:
            defer_source(results, owner, timedelta(minutes=1))
            return "skipped"
        if results.replace_one(owner, record).matched_count != 1:
            raise RuntimeError("Источник уже перешёл другому обработчику")
    except Exception:
        defer_source(results, owner, RETRY_DELAY)
        raise
    if reused_from is not None:
        print(f"{source['_id']} reused OCR from {reused_from}", flush=True)
        return "reused"
    return "written"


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


def run(storage, source_id=None, limit=1):
    credentials = configured_credentials()
    if not credentials:
        raise ValueError("Настройте учётные данные Yandex Vision OCR")
    vision = VisionOCR(*credentials)
    summary = {"written": 0, "skipped": 0, "failed": 0, "source_found": False}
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
        database = client.get_database(database_name, write_concern=WriteConcern("majority"))
        results = database.ocr_results
        for source in select_sources(database, source_id, limit):
            summary["source_found"] = True
            try:
                status = recognize_source(storage, vision, results, source, manual=source_id is not None)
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
    return summary


def handler(event, context):
    if event is None:
        event = {}
    if not isinstance(event, dict):
        raise ValueError("Ожидается JSON-объект или пустой запрос")
    source_id = event.get("source_id")
    if source_id is not None and (type(source_id) is not int or source_id < 1):
        raise ValueError("source_id должен быть положительным целым числом")
    storage = CloudStorage((getattr(context, "token", None) or {}).get("access_token"))
    summary = run(storage, source_id)
    if summary["failed"] or (source_id is not None and not summary["source_found"]):
        raise RuntimeError(f"OCR invocation failed: {summary}")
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
