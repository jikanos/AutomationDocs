# OCR Worker — схема MongoDB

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

Одна запись описывает одну успешную ревизию материала. Пример формы записи в `mongosh` приведён с условными значениями.

```javascript
{
  _id: ObjectId("000000000000000000000001"),
  source_id: 42,
  revision: 1,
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
- `revision` совпадает с номером папки. Диапазон от `1` до `100`. Worker учитывает занятые папки, прежние локальные ревизии и номера, уже зарегистрированные для материала в MongoDB.
- `processed_at` и `finished_at` хранятся как BSON Date в UTC.
- Пути в `files` считаются от папки материала из `receipt_result.relative_path`. Для нескольких оригиналов файлы одной ревизии лежат в её пронумерованных подпапках в порядке `receipt_result.files`.
- Текст и PDF хранятся в файлах. MongoDB хранит ссылки и метаданные.

Worker создаёт уникальный составной индекс при первом успешном результате.

```javascript
db.ocr_data.createIndex({ source_id: 1, revision: 1 }, { unique: true })
```

## Поля OCR в `sources`

| Исход | Поля |
|---|---|
| Успех | `ocr_result_id` типа ObjectId ссылается на готовую ревизию. `ocr_last_attempt` содержит `status: "succeeded"` и `finished_at`. |
| Сомнительная страница | `ocr_last_attempt` содержит `status: "needs_review"`, `finished_at`, `filename`, `page`, `reason` и `diagnostic_path`. Если номер страницы неизвестен, `page` равен `null`. Прежняя успешная ссылка остаётся действующей. |
| Временный сбой | Поля MongoDB остаются в прежнем состоянии. Подходящий материал попадает в следующий обычный прогон. |

После записи и проверки файлов Worker создаёт запись `ocr_data` и переключает ссылку в `sources` одной транзакцией. Перед обновлением он сверяет исходную запись `sources` с прочитанным состоянием. Существующие ревизии остаются доступны по их сохранённым путям.
