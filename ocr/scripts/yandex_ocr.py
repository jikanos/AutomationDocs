"""Client for whole-file recognition with Yandex Vision OCR."""

import base64
import json
import time
from contextlib import nullcontext
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from yandex_credentials import configured_credentials


MAX_FILE_SIZE = 10_000_000
MAX_PAGES = 200
MAX_IMAGE_PIXELS = 20_000_000
SUBMIT_TIMEOUT = 120
OCR_URL = 'https://ai.api.cloud.yandex.net/ocr/v1/'
OPERATION_URL = 'https://operation.api.cloud.yandex.net/operations/'


class YandexUnavailable(OSError):
    """The cloud attempt could not be completed and can be retried."""


class YandexRejected(ValueError):
    """The cloud service could not recognize this input."""


class VisionOCR:
    def __init__(self, api_key, folder_id, *, submit_lock=None, next_sync_start=None):
        self.headers = {
            'Authorization': f'Api-Key {api_key}',
            'x-folder-id': folder_id,
            'x-data-logging-enabled': 'false',
            'Content-Type': 'application/json',
        }
        self.submit_lock = nullcontext() if submit_lock is None else submit_lock
        self.next_sync_start = next_sync_start

    @classmethod
    def from_configuration(cls, *, submit_lock=None, next_sync_start=None):
        try:
            credentials = configured_credentials()
        except OSError as error:
            raise ValueError('Не удалось открыть хранилище учётных данных Windows для Vision OCR') from error
        if not credentials:
            raise ValueError('Для --yandex-fallback настройте учётные данные Vision OCR')
        return cls(*credentials, submit_lock=submit_lock, next_sync_start=next_sync_start)

    def request(self, url, *, stage, body=None, timeout=30):
        request = Request(url, data=body, headers=self.headers)
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode('utf-8')
        except HTTPError as error:
            status = error.code
            error.close()
            message = f'Vision OCR — {stage}: HTTP {status}'
            if status in (400, 413, 415, 422):
                raise YandexRejected(message) from None
            raise YandexUnavailable(message) from None
        except (HTTPException, OSError, UnicodeError) as error:
            cause = error.reason if isinstance(error, URLError) else error
            detail = str(cause)
            for secret in (self.headers['Authorization'].removeprefix('Api-Key '), self.headers['x-folder-id']):
                if secret:
                    detail = detail.replace(secret, '[скрыто]')
            detail = ' '.join(detail.split())[:300]
            raise YandexUnavailable(f'Vision OCR — {stage} (тайм-аут {timeout:g} с): '
                                    f'{type(cause).__name__}: {detail}') from None

    def submit(self, body, page_count, before_submit, on_operation, *, force_async=False):
        synchronous = page_count == 1 and not force_async
        method = 'recognizeText' if synchronous else 'recognizeTextAsync'
        with self.submit_lock:
            if synchronous and self.next_sync_start is not None:
                delay = self.next_sync_start.value - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            if before_submit is not None:
                before_submit()
            if synchronous and self.next_sync_start is not None:
                self.next_sync_start.value = time.monotonic() + 1
            response = json.loads(self.request(OCR_URL + method, stage=f'отправка {method}',
                                               body=body, timeout=SUBMIT_TIMEOUT))
            if not synchronous and on_operation is not None and isinstance(response.get('id'), str):
                on_operation(response['id'])
            return response

    def recognize(self, content, mime_type, page_count, languages, model='page', *,
                  operation_id=None, on_operation=None, before_submit=None, force_async=False):
        if len(content) > MAX_FILE_SIZE or page_count > MAX_PAGES:
            raise YandexRejected('Файл превышает лимит Vision OCR: 10 МБ или 200 страниц')

        body = json.dumps({
            'mimeType': mime_type,
            'languageCodes': languages,
            'model': model,
            'content': base64.b64encode(content).decode('ascii'),
        }).encode('utf-8')
        try:
            if operation_id is not None:
                rows = self.get_pages({'id': operation_id})
            else:
                response = self.submit(body, page_count, before_submit, on_operation,
                                       force_async=force_async)
                rows = [response] if page_count == 1 and not force_async else self.get_pages(response)

            pages = {}
            for row in rows:
                if row.get('error'):
                    raise YandexRejected('Vision OCR не смог распознать файл')
                result = row['result']
                index = int(result.get('page', 0)) if page_count == 1 else int(result['page'])
                annotation = result.get('textAnnotation', result.get('text_annotation'))
                if index in pages or not isinstance(annotation, dict):
                    raise ValueError('Invalid page annotation')
                pages[index] = annotation
            if set(pages) != set(range(page_count)):
                raise ValueError('Unexpected page indices')
        except YandexRejected:
            raise
        except (AttributeError, KeyError, TypeError, ValueError):
            raise YandexUnavailable('Vision OCR вернул неполный или некорректный результат') from None
        return [pages[index] for index in range(page_count)]

    def get_pages(self, operation):
        if operation.get('error'):
            raise YandexRejected('Vision OCR не смог запустить распознавание PDF')
        operation_id = operation['id']
        status_url = OPERATION_URL + quote(operation_id, safe='')
        deadline = time.monotonic() + 300
        while not operation.get('done'):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise YandexUnavailable('Истекло время ожидания Vision OCR')
            time.sleep(min(2, remaining))
            operation = json.loads(self.request(status_url, stage='проверка статуса операции',
                                                timeout=min(30, remaining)))
            if operation.get('error'):
                error_code = operation['error'].get('code')
                if error_code in (3, 9):
                    raise YandexRejected('Vision OCR не смог распознать PDF')
                raise YandexUnavailable(f'Ошибка операции Vision OCR (код {error_code})')
        url = OCR_URL + 'getRecognition?' + urlencode({'operationId': operation_id})
        return [json.loads(line) for line in self.request(url, stage='получение результата').splitlines()
                if line.strip()]
