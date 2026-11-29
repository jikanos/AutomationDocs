"""Run the local OCR Worker on materials selected from MongoDB Atlas."""

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import islice
from multiprocessing import get_context
from pathlib import Path
from tempfile import mkstemp
from uuid import uuid4

from bson import ObjectId
from PIL import UnidentifiedImageError
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pymongo.write_concern import WriteConcern

import local_ocr as worker


LANGUAGE = "rus+eng"
PROJECTION = {"receipt_result": 1, "ocr_result_id": 1, "ocr_revision": 1,
              "ocr_last_attempt": 1, "ocr_cloud_attempt": 1}
SHA256 = re.compile(r"[a-f0-9]{64}", re.IGNORECASE | re.ASCII)
CLOUD_BATCH_LIMIT = 10
CLOUD_LEASE = timedelta(hours=2)
CLOUD_RETRY_DELAY = timedelta(minutes=10)
ORIENTATION_REASONS = {"Не удалось уверенно определить ориентацию", "Неоднозначное направление встроенного текста"}
OTHER_OCR_REASONS = {"Слишком большой или неоднозначный наклон", "На непустой странице не найден читаемый текст",
                     "Низкая уверенность распознавания", "Проверка PDF выявила потерю текста"}


class SourceChanged(RuntimeError):
    pass


class CloudBatchLimitReached(RuntimeError):
    pass


class CloudBatch:
    def __init__(self, client, limit=CLOUD_BATCH_LIMIT, submissions=None, *, retry_finished=False):
        self.client = client
        self.limit = limit
        self.submissions = [] if submissions is None else submissions
        self.retry_finished = retry_finished

    @property
    def uploaded_files(self):
        return set(self.submissions)

    @property
    def requests(self):
        return len(self.submissions)

    @property
    def remaining(self):
        return None if self.limit is None else self.limit - len(self.uploaded_files)

    def claim(self, sources, source, restart=False):
        now = datetime.now(timezone.utc)
        previous = source.get('ocr_cloud_attempt')
        available_at = (previous or {}).get('available_at')
        if (restart and (previous or {}).get('status') == 'processing' and available_at
                and available_at.replace(tzinfo=timezone.utc) > now):
            raise SourceChanged('Облачная попытка по материалу ещё выполняется')
        retry_models = self.retry_finished and (previous or {}).get('status') == 'needs_review'
        attempt = dict({} if restart or retry_models else previous or {}, status='processing', token=uuid4().hex,
                       available_at=now + CLOUD_LEASE)
        if retry_models and 'local_failure' in previous:
            attempt['local_failure'] = previous['local_failure']
        attempt.setdefault('local_failure', source.get('ocr_last_attempt', {}))
        selector = unchanged_source(source)
        selector['ocr_cloud_attempt'] = previous if previous is not None else {'$exists': False}
        result = sources.update_one(selector, {'$set': {'ocr_cloud_attempt': attempt}})
        if not result.matched_count:
            raise SourceChanged('Материал уже взят другой копией Worker')
        return dict(source, ocr_cloud_attempt=attempt, _cloud_token=attempt['token'], _retry_cloud_models=retry_models)


class CloudMaterial:
    def __init__(self, batch, sources, source, directory):
        self.batch = batch
        self.sources = sources
        self.selector = unchanged_source(source)
        self.source_id = source['_id']
        self.directory = directory
        self.operations = source['ocr_cloud_attempt'].get('operations', {})
        self.cache_paths = set()
        self.retry_models = source.get('_retry_cloud_models', False)
        self.filename = None

    def recognize(self, content, mime_type, page_count, languages, model):
        key = hashlib.sha256(content).hexdigest() + '_' + model
        cache = worker.ocr_directory(self.directory) / f'.yandex-{key}.json'
        if cache.is_symlink():
            raise OSError('Файл кэша Vision OCR перенаправлен в другое место')
        if self.retry_models and cache not in self.cache_paths:
            cache.unlink(missing_ok=True)
        self.cache_paths.add(cache)
        if cache.is_file():
            print(f'source {self.source_id}: {self.filename} — Yandex {model}, сохранённый результат')
            return json.loads(cache.read_text(encoding='utf-8'))

        def before_submit():
            file_key = (self.source_id, self.filename)
            if self.batch.limit is not None:
                uploaded = self.batch.uploaded_files
                if len(uploaded) >= self.batch.limit and file_key not in uploaded:
                    raise CloudBatchLimitReached
            self.batch.submissions.append(file_key)
            print(f'source {self.source_id}: {self.filename} — Yandex {model}, страниц: {page_count}', flush=True)

        def save_operation(operation_id):
            result = self.sources.update_one(self.selector, {
                '$set': {f'ocr_cloud_attempt.operations.{key}': operation_id},
            })
            if not result.matched_count:
                raise SourceChanged('Не удалось сохранить операцию Vision OCR для изменившегося материала')
            self.operations[key] = operation_id

        operation_id = self.operations.get(key)
        if operation_id:
            print(f'source {self.source_id}: {self.filename} — Yandex {model}, получаем результат операции')
        result = self.batch.client.recognize(content, mime_type, page_count, languages, model,
                                             operation_id=operation_id, on_operation=save_operation,
                                             before_submit=before_submit)
        worker.write_diagnostic(cache, result)
        return result

    def finish(self, status):
        now = datetime.now(timezone.utc)
        available_at = now + CLOUD_RETRY_DELAY if status == 'temporary_error' else now
        self.sources.update_one({'_id': self.source_id, 'ocr_cloud_attempt.token': self.selector['ocr_cloud_attempt.token']},
                                {'$set': {'ocr_cloud_attempt.status': status, 'ocr_cloud_attempt.available_at': available_at}})
        if status in ('succeeded', 'needs_review'):
            for cache in self.cache_paths:
                try:
                    cache.unlink(missing_ok=True)
                except OSError:
                    print(f'source {self.source_id}: не удалось удалить временный ответ Vision OCR', file=sys.stderr)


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


def eligible_sources(sources, source_id, rerun, limit, cloud_queue=False, *, after_id=None, through_id=None,
                     retry_finished=False):
    query = {"receipt_result.files.0": {"$exists": True}}
    if cloud_queue:
        query.update({
            "ocr_result_id": {"$exists": False},
            "$or": [{"ocr_cloud_attempt": {"$exists": False},
                     "ocr_last_attempt.status": "needs_review",
                     "ocr_last_attempt.reason": {"$in": sorted(ORIENTATION_REASONS | OTHER_OCR_REASONS)}},
                    {"ocr_cloud_attempt.status": {"$in": ["processing", "deferred", "temporary_error"]},
                     "ocr_cloud_attempt.available_at": {"$lte": datetime.now(timezone.utc)}}],
        })
        if retry_finished:
            query['$or'].append({'ocr_cloud_attempt.status': 'needs_review',
                                 'ocr_last_attempt.status': 'needs_review', 'ocr_last_attempt.model': 'table'})
    elif not rerun:
        query.update({"ocr_result_id": {"$exists": False},
                      "ocr_last_attempt.status": {"$ne": "needs_review"},
                      "ocr_cloud_attempt.status": {"$nin": ["processing", "deferred", "temporary_error"]}})
    if source_id is not None:
        query["_id"] = source_id
    elif through_id is not None:
        query['_id'] = {'$lte': through_id}
        if after_id is not None:
            query['_id']['$gt'] = after_id
    with sources.find(query, PROJECTION).sort("_id", 1) as cursor:
        supported = (source for source in cursor if all(
            isinstance(file.get("filename"), str) and Path(file["filename"]).suffix.lower() in worker.EXTENSIONS
            for file in source["receipt_result"]["files"]
        ))
        return list(islice(supported, limit))


def eligible_source_batches(sources, through_id, batch_size, cloud_queue=False):
    after_id = None
    while batch := eligible_sources(sources, None, False, batch_size, cloud_queue, after_id=after_id,
                                    through_id=through_id, retry_finished=cloud_queue):
        yield batch
        after_id = batch[-1]['_id']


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


def check_archive_access(directory, write=False):
    try:
        with os.scandir(directory) as entries:
            next(entries, None)
        if write:
            descriptor, probe = mkstemp(prefix='.ocr-access-', dir=directory)
            try:
                with os.fdopen(descriptor, 'wb') as file:
                    file.write(b'OCR\n')
            finally:
                Path(probe).unlink()
    except OSError as error:
        access = 'чтения и записи' if write else 'чтения'
        raise OSError(f'Локальное хранилище недоступно для {access}: {directory}') from error


def unchanged_source(source):
    selector = {"_id": source["_id"], "receipt_result": source["receipt_result"]}
    for field in ("ocr_result_id", "ocr_last_attempt", "ocr_revision"):
        selector[field] = source.get(field, {"$exists": False})
    if '_cloud_token' in source:
        selector['ocr_cloud_attempt.token'] = source['_cloud_token']
    return selector


def publish_result(db, source, revision, artifacts, attempt):
    # Keep retries of the transaction tied to the same result identifier.
    result_id = ObjectId()
    finished = datetime.fromisoformat(attempt['finished_at'])
    ocr_data = db.ocr_data
    ocr_data.create_index([("source_id", 1), ("revision", 1)], unique=True)

    def register(session):
        last_attempt = dict(attempt, revision=revision, finished_at=finished)
        update = {'ocr_revision': revision, 'ocr_last_attempt': last_attempt}
        if attempt['status'] == 'succeeded':
            update['ocr_result_id'] = result_id
        if '_cloud_token' in source:
            if attempt.get('next_model') == 'table':
                update['ocr_cloud_attempt.status'] = 'processing'
                update['ocr_cloud_attempt.available_at'] = finished + CLOUD_LEASE
                table_files = source['ocr_cloud_attempt'].get('table_files', [])
                update['ocr_cloud_attempt.table_files'] = [*table_files, attempt['filename']]
            else:
                update['ocr_cloud_attempt.status'] = attempt['status']
                update['ocr_cloud_attempt.available_at'] = (finished + CLOUD_RETRY_DELAY
                                                            if attempt['status'] == 'temporary_error' else finished)
        updated = db.sources.update_one(unchanged_source(source), {"$set": update}, session=session)
        if updated.matched_count != 1:
            raise SourceChanged("Запись материала изменилась во время обработки")
        ocr_data.insert_one({"_id": result_id, "source_id": source["_id"], "revision": revision,
                             "processed_at": finished, "status": attempt['status'],
                             "attempt_path": attempt['diagnostic_path'], "files": artifacts}, session=session)

    with db.client.start_session() as session:
        session.with_transaction(register, write_concern=WriteConcern("majority"))
    return result_id


def occupied_revisions(db, source, directory, filenames):
    occupied = worker.legacy_revisions(directory, filenames)
    with db.ocr_data.find({"source_id": source["_id"]}, {"_id": 0, "revision": 1}) as revisions:
        occupied.update(row['revision'] for row in revisions)
    return occupied


def process_source(db, root, source, metadata, recognize, font, cloud=None, table_files=()):
    directory, files = source_files(root, source)
    if not isinstance(cloud, CloudMaterial):
        check_archive_access(directory, write=True)
    occupied = occupied_revisions(db, source, directory, [path.name for path, _ in files])
    context = {'source_id': source['_id'], 'started_at': datetime.now(timezone.utc).isoformat()}
    revision, destination = worker.begin_revision(directory, occupied, context)
    attempt = dict(context, status='succeeded')
    artifacts = []
    with worker.staging_directory(destination) as staging:
        for index, (path, expected_sha) in enumerate(files, 1):
            subdirectory = Path(str(index)) if len(files) > 1 else Path(".")
            file_staging = staging / subdirectory
            file_staging.mkdir(exist_ok=True)
            model = 'table' if path.name in table_files else 'page'
            try:
                previous = source.get('ocr_last_attempt', {})
                if isinstance(cloud, CloudMaterial):
                    previous = source['ocr_cloud_attempt']['local_failure']
                    cloud.filename = path.name
                if (isinstance(cloud, CloudMaterial) and previous.get('filename') == path.name
                        and previous.get('source_sha256', expected_sha) == expected_sha):
                    reason = previous['reason']
                    error_class = worker.LocalOrientationFailed if reason in ORIENTATION_REASONS else worker.LocalRecognitionFailed
                    failure = error_class(reason, page=previous.get('page'), source_sha256=expected_sha)
                    manifest = worker.build_cloud_result(path, file_staging, metadata, font, cloud, failure,
                                                         expected_sha, destination / subdirectory, model=model)
                else:
                    manifest = worker.build_with_fallback(path, file_staging, metadata, recognize, font,
                                                          cloud, expected_sha, destination / subdirectory, model=model)
                if manifest['source_sha256'] != expected_sha:
                    raise OSError('SHA-256 оригинала отличается от данных Приёмщика')
                worker.publish_file(file_staging, destination / subdirectory, revision, manifest)
            except worker.ReviewRequired as error:
                cause = error.__cause__
                temporary = (isinstance(cause, OSError) and not isinstance(cause, UnidentifiedImageError)
                             or error.details.get('source_sha256') != expected_sha)
                attempt.update(status='temporary_error' if temporary else 'needs_review', filename=path.name,
                               reason=str(error), **error.details)
                if isinstance(error, worker.CloudRecognitionFailed):
                    attempt['model'] = error.model
                    if not temporary and error.model == 'page':
                        attempt['next_model'] = 'table'
                break
            except CloudBatchLimitReached:
                attempt.update(status='deferred', filename=path.name, reason='Достигнут лимит файлов для Vision OCR')
                break
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                if isinstance(error, SourceChanged):
                    raise
                attempt.update(status='temporary_error', filename=path.name, reason=str(error))
                if isinstance(error, worker.YandexUnavailable):
                    attempt['model'] = model
                break
            relative = (destination / subdirectory).relative_to(directory)
            artifacts.append(dict(source_filename=manifest['source'], source_sha256=expected_sha,
                                  file_revision=revision, page_count=manifest['page_count'],
                                  searchable_pdf_path=(relative / 'searchable.pdf').as_posix(),
                                  pages_json_path=(relative / 'pages.json').as_posix()))
            if manifest.get('model') and 'model' not in attempt:
                attempt['model'] = manifest['model']

    attempt.update(finished_at=datetime.now(timezone.utc).isoformat(),
                   diagnostic_path=(destination / 'attempt.json').relative_to(directory).as_posix())
    worker.finish_revision(destination, revision, attempt)
    publish_result(db, source, revision, artifacts, attempt)
    print(f"source {source['_id']}: ревизия {revision}, {attempt['diagnostic_path']}", flush=True)
    return 'retry_table' if attempt.get('next_model') else attempt['status']


def run_source(db, root, source, metadata, recognize, font, cloud=None):
    table_files = set(source.get('ocr_cloud_attempt', {}).get('table_files', [])) if isinstance(cloud, CloudMaterial) else set()
    try:
        while True:
            status = process_source(db, root, source, metadata, recognize, font, cloud, table_files)
            if status != 'retry_table':
                break
            current = db.sources.find_one({'_id': source['_id']}, PROJECTION)
            previous = (current or {}).get('ocr_last_attempt', {})
            if (not current or current['receipt_result'] != source['receipt_result']
                    or previous.get('next_model') != 'table' or previous.get('filename') in table_files):
                raise SourceChanged('Не удалось продолжить попытку распознавания моделью table')
            table_files.add(previous['filename'])
            if isinstance(cloud, CloudMaterial):
                if current.get('ocr_cloud_attempt', {}).get('token') != source['_cloud_token']:
                    raise SourceChanged('Материал обрабатывается другой копией Worker')
                current['_cloud_token'] = source['_cloud_token']
                cloud.selector = unchanged_source(current)
            source = current
    except CloudBatchLimitReached:
        status = 'deferred'
    except (OSError, ValueError, KeyError, SourceChanged) as error:
        print(f"source {source['_id']}: {error}", file=sys.stderr)
        status = "temporary_error"
    print(f"source {source['_id']}: {status}", flush=True)
    return status


def run_cloud_material(db, root, source, metadata, recognize, font, batch, restart=False):
    try:
        directory, _ = source_files(root, source)
        check_archive_access(directory, write=True)
        claimed = batch.claim(db.sources, source, restart=restart)
    except (OSError, ValueError, KeyError, SourceChanged) as error:
        print(f"source {source['_id']}: {error}", file=sys.stderr)
        return 'temporary_error'
    cloud = CloudMaterial(batch, db.sources, claimed, directory)
    status = run_source(db, root, claimed, metadata, recognize, font, cloud)
    cloud.finish(status)
    return status


def report_cloud_batch(batch):
    print(f'Файлов отправлено в Yandex Vision OCR: {len(batch.uploaded_files)}, запросов: {batch.requests}')


def run_cloud_queue(db, root, sources, metadata, recognize, font, client, restart=False, limit=CLOUD_BATCH_LIMIT,
                    *, retry_finished=False):
    batch = CloudBatch(client, limit, retry_finished=retry_finished)
    outcomes = []
    for source in sources:
        if batch.remaining == 0:
            break
        outcomes.append(run_cloud_material(db, root, source, metadata, recognize, font, batch, restart))
    report_cloud_batch(batch)
    return outcomes


def run_cloud_process(source, *, uri, database, root, models, limit, submissions, submit_lock, next_sync_start,
                      retry_finished):
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding='utf-8', write_through=True)
    cloud = worker.VisionOCR.from_configuration(submit_lock=submit_lock, next_sync_start=next_sync_start)
    batch = CloudBatch(cloud, limit, submissions, retry_finished=retry_finished)
    tesseract = worker.tesserocr
    with (MongoClient(uri, serverSelectionTimeoutMS=8000, appname='AutomationDocs OCR Worker') as client,
          tesseract.PyTessBaseAPI(path=models, lang=LANGUAGE, psm=tesseract.PSM.AUTO) as engine,
          tesseract.PyTessBaseAPI(path=models, lang='osd', psm=tesseract.PSM.OSD_ONLY) as orientation):
        recognize = partial(worker.recognize_scan, engine=engine, orientation_engine=orientation)
        return run_cloud_material(client[database], root, source, worker.tesseract_metadata(LANGUAGE), recognize,
                                  worker.ocr_font(), batch)


def run_parallel_cloud_queue(uri, database, root, sources, models, limit, workers, *, retry_finished=False):
    # PyMuPDF documents and Tesseract engines belong to separate processes.
    context = get_context('spawn')
    with context.Manager() as manager:
        submissions = manager.list()
        run_material = partial(run_cloud_process, uri=uri, database=database, root=root, models=models, limit=limit,
                               submissions=submissions, submit_lock=manager.Lock(),
                               next_sync_start=manager.Value('d', 0.0), retry_finished=retry_finished)
        with ProcessPoolExecutor(max_workers=workers, mp_context=context) as executor:
            pending = {executor.submit(run_material, source): index for index, source in enumerate(sources)}
            outcomes = [None] * len(pending)
            for completed, result in enumerate(as_completed(pending), 1):
                outcomes[pending[result]] = result.result()
                print(f'Завершено в параллельной очереди Vision OCR: {completed} из {len(pending)}', flush=True)
        report_cloud_batch(CloudBatch(None, limit, submissions))
    return outcomes


def run_all_queues(db, uri, root, models, metadata, recognize, font, cloud, local_batch_size, cloud_workers):
    # Bound the run to materials already in the archive. A failed material is attempted once per queue.
    last = db.sources.find_one({'receipt_result.files.0': {'$exists': True}}, {'_id': 1}, sort=[('_id', -1)])
    outcomes = {}
    if last is not None:
        through_id = last['_id']
        for batch in eligible_source_batches(db.sources, through_id, local_batch_size):
            print(f'Локальная очередь: материалов в партии {len(batch)}', flush=True)
            for source in batch:
                outcomes[source['_id']] = run_source(db, root, source, metadata, recognize, font)
        if cloud is not None:
            for batch in eligible_source_batches(db.sources, through_id, CLOUD_BATCH_LIMIT, cloud_queue=True):
                print(f'Очередь Яндекса: материалов в партии {len(batch)}', flush=True)
                parallel = min(cloud_workers, len(batch))
                if parallel > 1:
                    print(f'Параллельных материалов в Vision OCR: {parallel}', flush=True)
                    statuses = run_parallel_cloud_queue(uri, db.name, root, batch, models, None, parallel,
                                                        retry_finished=True)
                else:
                    statuses = run_cloud_queue(db, root, batch, metadata, recognize, font, cloud, limit=None,
                                               retry_finished=True)
                outcomes.update((source['_id'], status) for source, status in zip(batch, statuses, strict=True))
    summary = Counter(outcomes.values())
    print('Итог запуска:', json.dumps(summary, ensure_ascii=False))
    return 0 if set(summary).issubset({'succeeded'}) else 2


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True, help="локальная папка материалов Приёмщика")
    parser.add_argument("--database", required=True)
    parser.add_argument("--tessdata", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--total-limit", type=int, help="общий лимит материалов за один запуск")
    parser.add_argument('--all', action='store_true', help='обработать всю доступную очередь на момент запуска')
    parser.add_argument('--cloud-workers', type=int, choices=(1, 2, 3, 4), default=1,
                        help='число параллельных материалов в очереди Vision OCR')
    parser.add_argument("--source-id", type=int)
    parser.add_argument("--rerun", action="store_true", help="явно повторить OCR выбранного source")
    parser.add_argument("--yandex-fallback", action="store_true",
                        help="после локальной очереди запустить Vision OCR (до 10 файлов без --all)")
    parser.add_argument("--check-archive", action="store_true", help="проверить доступ к архиву и завершить запуск")
    args = parser.parse_args()
    if args.limit < 1 or (args.total_limit is not None and args.total_limit < 1) or (args.rerun and args.source_id is None):
        parser.error("Лимит должен быть положительным. Для --rerun нужен --source-id.")
    if args.all and (args.total_limit is not None or args.source_id is not None):
        parser.error('--all нельзя использовать вместе с --total-limit или --source-id.')
    try:
        root = args.archive_root.resolve()
        check_archive_access(root, write=True)
    except OSError as error:
        parser.error(str(error))
    if args.check_archive:
        print(f"Локальный архив доступен для чтения и записи: {root}")
        return 0
    try:
        cloud = worker.VisionOCR.from_configuration() if args.yandex_fallback else None
    except ValueError as error:
        parser.error(str(error))
    try:
        uri = atlas_uri()
    except (OSError, ValueError):
        parser.error("Не удалось открыть сохранённое подключение. Сохраните его заново из этой учётной записи Windows.")
    if not uri:
        parser.error("Сохраните подключение через Save Atlas connection.cmd или задайте OCR_MONGODB_URI")

    models = str(args.tessdata.resolve())
    tesseract = worker.tesserocr
    try:
        with MongoClient(uri, serverSelectionTimeoutMS=8000, appname="AutomationDocs OCR Worker") as client:
            db = client[args.database]
            queue_enabled = cloud is not None and args.source_id is None
            if not args.all:
                local_limit = min(args.limit, args.total_limit) if args.total_limit is not None else args.limit
                sources = eligible_sources(db.sources, args.source_id, args.rerun, local_limit)
                print(f"Выбрано материалов: {len(sources)}")
                if not sources and not queue_enabled:
                    return 0
            with (tesseract.PyTessBaseAPI(path=models, lang=LANGUAGE, psm=tesseract.PSM.AUTO) as engine,
                  tesseract.PyTessBaseAPI(path=models, lang="osd", psm=tesseract.PSM.OSD_ONLY) as orientation):
                recognize = partial(worker.recognize_scan, engine=engine, orientation_engine=orientation)
                metadata, font = worker.tesseract_metadata(LANGUAGE), worker.ocr_font()
                if args.all:
                    return run_all_queues(db, uri, root, models, metadata, recognize, font, cloud,
                                          args.limit, args.cloud_workers)
                outcomes = [run_source(db, root, source, metadata, recognize, font)
                            for source in sources]
                if cloud and args.source_id is not None and outcomes == ['needs_review']:
                    source = db.sources.find_one({'_id': args.source_id}, PROJECTION)
                    attempt = (source or {}).get('ocr_last_attempt', {})
                    if attempt.get('reason') in ORIENTATION_REASONS | OTHER_OCR_REASONS:
                        outcomes = run_cloud_queue(db, root, [source], metadata, recognize, font, cloud, restart=True)
                elif queue_enabled:
                    local_pending = bool(eligible_sources(db.sources, None, False, 1))
                    if local_pending:
                        print('В локальной очереди ещё есть материалы. Очередь Яндекса отложена.')
                    else:
                        limit = CLOUD_BATCH_LIMIT if args.total_limit is None else min(
                            CLOUD_BATCH_LIMIT, args.total_limit - len(sources))
                        if limit:
                            pending = eligible_sources(db.sources, None, False, limit, cloud_queue=True)
                            print(f'Выбрано проблемных материалов: {len(pending)}')
                            parallel = min(args.cloud_workers, len(pending))
                            if parallel > 1:
                                print(f'Параллельных материалов в Vision OCR: {parallel}', flush=True)
                                outcomes.extend(run_parallel_cloud_queue(uri, args.database, root, pending,
                                                                         models, limit, parallel))
                            else:
                                outcomes.extend(run_cloud_queue(db, root, pending, metadata, recognize, font, cloud,
                                                                limit=limit))
                        else:
                            print('Достигнут общий лимит материалов. Очередь Яндекса отложена.')
                    print('Итог запуска:', json.dumps(Counter(outcomes), ensure_ascii=False))
                return 0 if all(status == "succeeded" for status in outcomes) else 2
    except PyMongoError as error:
        print(f"Ошибка MongoDB: {type(error).__name__}. Проверьте подключение и права в Atlas.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
