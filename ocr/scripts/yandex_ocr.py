"""Client for whole-file recognition with Yandex Vision OCR."""

import base64
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from yandex_credentials import configured_credentials


MAX_FILE_SIZE = 10_000_000
MAX_PAGES = 200
MAX_IMAGE_PIXELS = 20_000_000
OCR_URL = 'https://ai.api.cloud.yandex.net/ocr/v1/'
OPERATION_URL = 'https://operation.api.cloud.yandex.net/operations/'


class YandexUnavailable(OSError):
    """The cloud attempt could not be completed and can be retried."""


class YandexRejected(ValueError):
    """The cloud service could not recognize this input."""


class VisionOCR:
    def __init__(self, api_key, folder_id):
        self.headers = {
            'Authorization': f'Api-Key {api_key}',
            'x-folder-id': folder_id,
            'x-data-logging-enabled': 'false',
            'Content-Type': 'application/json',
        }

    @classmethod
    def from_configuration(cls):
        try:
            credentials = configured_credentials()
        except OSError as error:
            raise ValueError('Не удалось открыть хранилище учётных данных Windows для Vision OCR') from error
        if not credentials:
            raise ValueError('Для --yandex-fallback настройте учётные данные Vision OCR')
        return cls(*credentials)

    def request(self, url, body=None, timeout=30):
        request = Request(url, data=body, headers=self.headers)
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read().decode('utf-8')
        except HTTPError as error:
            status = error.code
            error.close()
            if status in (400, 413, 415, 422):
                raise YandexRejected(f'Vision OCR отклонил файл (HTTP {status})') from None
            raise YandexUnavailable(f'Vision OCR вернул HTTP {status}') from None
        except (URLError, OSError, UnicodeError):
            raise YandexUnavailable('Не удалось получить ответ Vision OCR') from None

    def recognize(self, content, mime_type, page_count, languages, model='page', *,
                  operation_id=None, on_operation=None, before_submit=None):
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
            elif page_count == 1:
                if before_submit is not None:
                    before_submit()
                rows = [json.loads(self.request(OCR_URL + 'recognizeText', body))]
            else:
                if before_submit is not None:
                    before_submit()
                operation = json.loads(self.request(OCR_URL + 'recognizeTextAsync', body))
                if on_operation is not None and isinstance(operation.get('id'), str):
                    on_operation(operation['id'])
                rows = self.get_pages(operation)

            pages = {}
            for row in rows:
                if row.get('error'):
                    raise YandexRejected('Vision OCR не смог распознать файл')
                result = row['result']
                index = int(result['page']) if page_count > 1 else 0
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
            operation = json.loads(self.request(status_url, timeout=min(30, remaining)))
            if operation.get('error'):
                error_code = operation['error'].get('code')
                if error_code in (3, 9):
                    raise YandexRejected('Vision OCR не смог распознать PDF')
                raise YandexUnavailable(f'Ошибка операции Vision OCR (код {error_code})')
        url = OCR_URL + 'getRecognition?' + urlencode({'operationId': operation_id})
        return [json.loads(line) for line in self.request(url).splitlines() if line.strip()]
