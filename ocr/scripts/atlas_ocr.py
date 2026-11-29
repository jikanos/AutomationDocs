"""Run the local OCR Worker on materials selected from MongoDB Atlas."""

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from functools import partial
from itertools import islice
from pathlib import Path

from bson import ObjectId
from PIL import UnidentifiedImageError
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pymongo.write_concern import WriteConcern

import local_ocr as worker


LANGUAGE = "rus+eng"
PROJECTION = {"receipt_result": 1, "ocr_result_id": 1, "ocr_last_attempt": 1}
SHA256 = re.compile(r"[a-f0-9]{64}", re.IGNORECASE | re.ASCII)


class SourceChanged(RuntimeError):
    pass


def atlas_uri():
    value = os.environ.get("OCR_MONGODB_URI")
    if value:
        return value
    if sys.platform != "win32":
        return None
    secret = Path(os.environ["LOCALAPPDATA"]) / "AutomationDocs" / "ocr-atlas.dpapi"
    if not secret.is_file():
        return None
    return decrypt_windows_uri(secret.read_text(encoding="utf-8"))


def decrypt_windows_uri(encrypted):
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    payload = bytes.fromhex(encrypted)
    buffer = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
    source, plain = DataBlob(len(payload), buffer), DataBlob()
    decrypt = ctypes.WinDLL("crypt32", use_last_error=True).CryptUnprotectData
    decrypt.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    decrypt.restype = wintypes.BOOL
    if not decrypt(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(plain)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(plain.data, plain.size).decode("utf-16-le")
    finally:
        ctypes.memset(plain.data, 0, plain.size)
        release = ctypes.WinDLL("kernel32").LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(plain.data)


def eligible_sources(sources, source_id, rerun, limit):
    query = {"receipt_result.files.0": {"$exists": True}}
    if not rerun:
        query.update({"ocr_result_id": {"$exists": False},
                      "ocr_last_attempt.status": {"$ne": "needs_review"}})
    if source_id is not None:
        query["_id"] = source_id
    with sources.find(query, PROJECTION).sort("_id", 1) as cursor:
        supported = (source for source in cursor if all(
            isinstance(file.get("filename"), str) and Path(file["filename"]).suffix.lower() in worker.EXTENSIONS
            for file in source["receipt_result"]["files"]
        ))
        return list(islice(supported, limit))


def source_files(root, source):
    receipt = source["receipt_result"]
    directory = (root / receipt["relative_path"]).resolve()
    if not directory.is_relative_to(root):
        raise ValueError("Путь материала выходит за пределы архива")
    files = []
    used_names = set()
    for entry in receipt["files"]:
        name, digest = entry["filename"], entry["sha256"]
        if Path(name).name != name or any(char in name for char in "/\\:") or name.casefold() in used_names:
            raise ValueError("Некорректное или повторяющееся имя исходного файла")
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError("В записи отсутствует корректный SHA-256 оригинала")
        path = directory / name
        if not path.resolve().is_relative_to(directory):
            raise ValueError("Путь исходного файла выходит за пределы папки материала")
        used_names.add(name.casefold())
        files.append((path, digest.lower()))
    return directory, files


def unchanged_source(source):
    selector = {"_id": source["_id"], "receipt_result": source["receipt_result"]}
    for field in ("ocr_result_id", "ocr_last_attempt"):
        selector[field] = source.get(field, {"$exists": False})
    return selector


def mark_review(db, source, path, directory, error):
    diagnostic = directory / f"{path.name}.review.json"
    worker.write_diagnostic(diagnostic, dict(status="review_required", source=path.name,
                                             reason=str(error), **error.details))
    result = db.sources.update_one(unchanged_source(source), {"$set": {"ocr_last_attempt": {
        "status": "needs_review", "finished_at": datetime.now(timezone.utc), "filename": path.name,
        "page": error.details.get("page"), "reason": str(error), "diagnostic_path": diagnostic.name,
    }}})
    if result.matched_count != 1:
        raise SourceChanged("Запись материала изменилась во время обработки")
    return "needs_review"


def publish_result(db, source, revision, artifacts):
    # Keep retries of the transaction tied to the same result identifier.
    result_id = ObjectId()
    finished = datetime.now(timezone.utc)
    ocr_data = db.ocr_data
    ocr_data.create_index([("source_id", 1), ("revision", 1)], unique=True)

    def register(session):
        updated = db.sources.update_one(unchanged_source(source), {"$set": {
            "ocr_result_id": result_id,
            "ocr_last_attempt": {"status": "succeeded", "finished_at": finished},
        }}, session=session)
        if updated.matched_count != 1:
            raise SourceChanged("Запись материала изменилась во время обработки")
        ocr_data.insert_one({"_id": result_id, "source_id": source["_id"], "revision": revision,
                             "processed_at": finished, "files": artifacts}, session=session)

    with db.client.start_session() as session:
        session.with_transaction(register, write_concern=WriteConcern("majority"))
    return result_id


def process_source(db, root, source, metadata, recognize, font):
    directory, files = source_files(root, source)
    with worker.staging_directory(directory) as staging:
        prepared = []
        for index, (path, expected_sha) in enumerate(files, 1):
            subdirectory = Path(str(index)) if len(files) > 1 else Path(".")
            file_staging = staging / subdirectory
            file_staging.mkdir(exist_ok=True)
            try:
                manifest = worker.build_result(path, file_staging, metadata, recognize, font)
            except worker.ReviewRequired as error:
                cause = error.__cause__
                if isinstance(cause, OSError) and not isinstance(cause, UnidentifiedImageError):
                    raise OSError("Временный сбой при чтении или записи файла") from error
                if error.details.get("source_sha256") != expected_sha:
                    raise OSError("Не удалось подтвердить SHA-256 оригинала") from error
                return mark_review(db, source, path, directory, error)
            if manifest["source_sha256"] != expected_sha:
                raise OSError("SHA-256 оригинала отличается от данных Приёмщика")
            prepared.append((subdirectory, manifest))

        occupied = worker.legacy_revisions(directory, [path.name for path, _ in files])
        with db.ocr_data.find({"source_id": source["_id"]}, {"_id": 0, "revision": 1}) as revisions:
            occupied.update(row["revision"] for row in revisions)
        revision, destination = worker.publish_revision(staging, directory, prepared, occupied)
        relative = destination.relative_to(directory)
        artifacts = [dict(source_filename=manifest["source"], source_sha256=manifest["source_sha256"],
                          file_revision=revision, page_count=manifest["page_count"],
                          searchable_pdf_path=(relative / subdirectory / "searchable.pdf").as_posix(),
                          pages_json_path=(relative / subdirectory / "pages.json").as_posix())
                     for subdirectory, manifest in prepared]

        result_id = publish_result(db, source, revision, artifacts)
        print(f"source {source['_id']}: ревизия {revision}, ocr_result_id = {result_id}")
        return "succeeded"


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True, help="локальная папка материалов Приёмщика")
    parser.add_argument("--database", required=True)
    parser.add_argument("--tessdata", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--source-id", type=int)
    parser.add_argument("--rerun", action="store_true", help="явно повторить OCR выбранного source")
    args = parser.parse_args()
    if args.limit < 1 or (args.rerun and args.source_id is None):
        parser.error("Лимит должен быть положительным. Для --rerun нужен --source-id.")
    if not args.archive_root.is_dir():
        parser.error("Локальный архив недоступен")
    try:
        uri = atlas_uri()
    except (OSError, ValueError):
        parser.error("Не удалось открыть сохранённое подключение. Сохраните его заново из этой учётной записи Windows.")
    if not uri:
        parser.error("Сохраните подключение через Save Atlas connection.cmd или задайте OCR_MONGODB_URI")

    root = args.archive_root.resolve()
    models = str(args.tessdata.resolve())
    tesseract = worker.tesserocr
    try:
        with MongoClient(uri, serverSelectionTimeoutMS=8000, appname="AutomationDocs OCR Worker") as client:
            db = client[args.database]
            sources = eligible_sources(db.sources, args.source_id, args.rerun, args.limit)
            print(f"Выбрано материалов: {len(sources)}")
            if not sources:
                return 0
            with (tesseract.PyTessBaseAPI(path=models, lang=LANGUAGE, psm=tesseract.PSM.AUTO) as engine,
                  tesseract.PyTessBaseAPI(path=models, lang="osd", psm=tesseract.PSM.OSD_ONLY) as orientation):
                recognize = partial(worker.recognize_scan, engine=engine, orientation_engine=orientation)
                metadata, font = worker.tesseract_metadata(LANGUAGE), worker.ocr_font()
                outcomes = []
                for source in sources:
                    try:
                        status = process_source(db, root, source, metadata, recognize, font)
                    except worker.RevisionLimitReached as error:
                        print(f"source {source['_id']}: {error}")
                        status = "revision_limit"
                    except (OSError, ValueError, KeyError, SourceChanged):
                        status = "temporary_error"
                    outcomes.append(status)
                    print(f"source {source['_id']}: {status}")
                return 0 if all(status == "succeeded" for status in outcomes) else 2
    except PyMongoError as error:
        print(f"Ошибка MongoDB: {type(error).__name__}. Проверьте подключение и права в Atlas.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
