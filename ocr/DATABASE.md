# OCR Worker — схема MongoDB

> Здесь описана прежняя схема Atlas с `ocr_data`. В Yandex StoreDoc используется [коллекция `ocr_results`](STOREDOC.md#как-устроена-запись-в-ocr_results).

Worker использует `sources` Приёмщика и добавляет собственную коллекцию `ocr_data`. База задаётся параметром запуска. Формат исходных данных описан в [схеме Приёмщика](../receiver/DATABASE.md).

## Выборка из `sources`

```javascript
db.sources.find({
  "receipt_result.files.0": { $exists: true },
  ocr_result_id: { $exists: false },
  "ocr_last_attempt.status": { $ne: "needs_review" }
}).sort({ _id: 1 })
```

Worker применяет лимит к материалам поддерживаемых форматов. Из `receipt_result` он берёт `relative_path` и `files[].filename` для доступа к оригиналу и `files[].sha256` для сверки контрольной суммы. Для явного повторного прогона применяются `--source-id` и `--rerun`.

## Коллекция `ocr_data`

Одна запись описывает одну завершённую попытку обработки материала. Пример успешной попытки в `mongosh` приведён с условными значениями.

```javascript
{
  _id: ObjectId("000000000000000000000001"),
  source_id: 42,
  revision: 1,
  status: "succeeded",
  attempt_path: "ocr_data/1/attempt.json",
  processed_at: ISODate("2026-01-01T00:00:00Z"),
  files: [{
    source_filename: "example.pdf",
    source_sha256: "<SHA-256 оригинала>",
    file_revision: 1,
    page_count: 3,
    searchable_pdf_path: "ocr_data/1/searchable.pdf",
    pages_json_path: "ocr_data/1/pages.json"
  }]
}
```

- `source_id` связывает запись с числовым `sources._id`.
- `revision` совпадает с номером папки. Worker берёт следующий номер после максимального на диске или в MongoDB.
- `processed_at` и `finished_at` хранятся как BSON Date в UTC.
- Пути в `files` считаются от папки материала из `receipt_result.relative_path`. Для нескольких оригиналов файлы одной ревизии лежат в её пронумерованных подпапках в порядке `receipt_result.files`.
- Текст и PDF хранятся в файлах. MongoDB хранит ссылки и метаданные.

Worker создаёт уникальный составной индекс при регистрации первой ревизии.

```javascript
db.ocr_data.createIndex({ source_id: 1, revision: 1 }, { unique: true })
```

## Поля OCR в `sources`

| Исход | Поля |
|---|---|
| Успех | `ocr_revision` — номер текущей попытки. `ocr_last_attempt` содержит `status: "succeeded"`, `revision`, `finished_at` и `diagnostic_path`. `ocr_result_id` ссылается на готовую ревизию. |
| Сомнительная страница | В `ocr_revision` записан новый номер. `ocr_last_attempt` содержит `status: "needs_review"`, `revision`, `finished_at`, `filename`, `page`, `reason` и `diagnostic_path`. Прежняя успешная ссылка остаётся действующей. |
| Временный сбой или отложенная попытка | Текущая ревизия сохраняется со статусом `temporary_error` или `deferred`. Очередь повторов учитывает состояние локальной и облачной обработки. |

После записи и проверки файлов Worker создаёт запись `ocr_data` и переключает ссылку в `sources` одной транзакцией. Перед обновлением он сверяет исходную запись `sources` с прочитанным состоянием. Существующие ревизии остаются доступны по их сохранённым путям.

В поле `ocr_cloud_attempt` пакетный Worker хранит причину локального отказа, состояние облачной обработки, время следующей доступной попытки, идентификатор захвата записи и ID асинхронных операций Vision OCR. `table_files` указывает, для каких файлов следующая модель — `table` после непригодного результата `page`. Копия ответа API хранится в отдельной ревизии каждой модели. Временный кэш для повторов находится внутри `ocr_data` и очищается после успешной публикации или окончательного отказа.
