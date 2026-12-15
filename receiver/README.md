# Receiver Gmail в Yandex Cloud Functions

`receiver-gmail` развёрнут как функция **Yandex Cloud Functions**. При вызове функция принимает письма из одного ящика Gmail. Оригиналы вложений хранятся в Object Storage, учёт поступлений и материалов ведётся в Yandex StoreDoc.

[Схема StoreDoc](DATABASE.md) · [Инструкции для разработки](AGENT.md)

Публикация в Git не запускает функцию. Развёртывание и настройка триггера выполняются отдельно.

## Структура кода

[Настройка очереди для новых источников](../ocr/QUEUE.md) · [Проверка без обработки писем](../ocr/QUEUE.md#проверка-доставки)

- [`receiver.py`](receiver.py) — точка входа Cloud Functions и настройки запуска.
- `receiver_core/pipeline.py` — обработка писем и вложений.
- `receiver_core/gmail.py` — Gmail API, письмо и вложения.
- `receiver_core/filters.py` — стоп-слова и размеры изображений.
- `receiver_core/object_storage.py` — загрузка оригиналов и сверка SHA‑256.
- `receiver_core/storedoc.py` — запись поступлений, материалов, счётчиков и заданий на распознавание.
- `receiver_core/ocr_queue.py` — отправка в Yandex Message Queue после записи в StoreDoc.
- `receiver_core/diagnostics.py` — журнал и сведения об ошибках.

## Локальные тесты

Из каталога `receiver` выполните `python -B -m unittest discover -s tests`. Тесты используют подмены внешних сервисов.

## Порядок приёма

1. Получить очередную страницу идентификаторов писем и разом проверить их в `receipts`. Письма с уже зарегистрированным `message_id` пропускаются до чтения письма и скачивания вложений.
2. Проверить заголовки по списку стоп-слов. При совпадении учесть письмо в `receipts` без скачивания вложений и записей в `sources`.
3. Скачать именованные вложения. Для изображений проверить размер в пикселях. Если хотя бы одна сторона меньше 200 пикселей, пропустить изображение. Если размеры определить не удалось, записать событие `gmail_image_dimensions_unknown` и сохранить вложение по обычным правилам. Для каждого прошедшего отбор вложения зарезервировать числовой `source_id` в StoreDoc по Gmail ID письма и номеру вложения. Сохранить оригинал под ключом `{source_id}/{имя_файла}`, например `1256/document.pdf`. Скачать сохранённую копию и сверить размер и SHA‑256 с исходными байтами Gmail.
4. После успешной проверки всех прошедших отбор вложений одной транзакцией записать поступление и по одному материалу на вложение. Внутри транзакции повторно проверить `message_id`, выделить ID поступления, записать `receipts` и `sources` и удалить резервирования письма. При сбое резервирования и уже загруженные объекты сохраняются. Повторный запуск использует те же ID и проверяет объекты по тем же ключам.

[Схема StoreDoc и ключи объектов](DATABASE.md)

## Настройка Cloud Functions

Используйте нешардированный кластер StoreDoc с набором реплик. Пользователю функции `receiver_gmail` нужна роль `readWrite` на базе `automationdocs`. Укажите общую VPC для кластера и функции. В группе безопасности, назначенной кластеру, проверьте доступ функции по TCP 27018 из диапазона `198.19.0.0/16`. Если существующее правило уже разрешает этот трафик, дополнительное правило для подключения не требуется. Сети функции нужны подсети во всех зонах доступности и исходящий HTTPS к Gmail и Object Storage. [Создание кластера](https://yandex.cloud/ru/docs/storedoc/operations/cluster-create) · [Сеть Cloud Functions](https://yandex.cloud/ru/docs/functions/concepts/networking) · [Подключение к StoreDoc](https://yandex.cloud/ru/docs/storedoc/operations/connect/)

| Настройка | Значение |
| --- | --- |
| `RECEIVER_STOREDOC_HOSTS` | FQDN хостов с портом через запятую, например `host1.mdb.yandexcloud.net:27018,host2.mdb.yandexcloud.net:27018`. |
| `RECEIVER_STOREDOC_DATABASE` | `automationdocs`. |
| `RECEIVER_STOREDOC_USER` | `receiver_gmail`. |
| `RECEIVER_STOREDOC_PASSWORD` | Привязка ключа с паролем из текущей версии секрета пользователя `receiver_gmail` в Lockbox. Сервисному аккаунту функции нужна роль `lockbox.payloadViewer` на этот секрет. |
| `RECEIVER_OCR_QUEUE_URL` | URL рабочей входной очереди OCR. Без него приёмщик работает с прежними настройками, задания не создаёт. |
| `RECEIVER_YMQ_ACCESS_KEY_ID`, `RECEIVER_YMQ_SECRET_ACCESS_KEY` | Привязки Lockbox для статического ключа отправителя YMQ с ролью `ymq.writer`. |
| `RECEIVER_STORAGE_BUCKET` | Имя закрытого бакета для оригиналов. На бакете сервисному аккаунту функции нужна роль `storage.uploader`. |
| `GOOGLE_CLIENT_ID` | ID OAuth-клиента Google с включённым Gmail API. |
| `GOOGLE_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` | Привязки существующего секрета Gmail в Lockbox. |
| `RECEIVER_GMAIL_ACCOUNT` | Адрес настроенного ящика. Функция сверяет адрес с Gmail перед приёмом. |
| `RECEIVER_GMAIL_QUERY` | Дополнительный фильтр Gmail. `has:attachment` добавляется автоматически. |
| `RECEIVER_GMAIL_STOP_WORDS` | Список слов, фраз, точных адресов и доменов через точку с запятой или перенос строки. Например, `рассылка;robot@example.com;@example.org`. Правило `@example.org` проверяет точный домен адреса в поле From. Слова, фразы и точные адреса проверяются по теме и заголовкам From, To, Cc, Reply-To и Bcc без учёта регистра. Пустое значение отключает проверку. |
| `RECEIVER_LIMIT`, `RECEIVER_MAX_PAGES` | Лимит новых писем за запуск, по умолчанию 1. Лимит страниц поиска, по умолчанию 10. Увеличьте лимит страниц или сузьте запрос, если в ответе `scan_truncated: true`. |

Подключение к StoreDoc использует TLS с проверкой имени хоста и доверенным корневым сертификатом `RootCA.pem` из официальной документации Yandex Cloud. В корне ZIP находятся `receiver.py`, пакет `receiver_core/`, `requirements.txt` и `RootCA.pem`. Для функции задайте Python 3.14, точку входа `receiver.handler`, 512 МБ и тайм-аут 120 секунд. Для диагностического запуска только с Gmail оставьте настройки StoreDoc и бакета пустыми. При сохранении в Object Storage функция использует StoreDoc для резервирования ID. [Сертификат и параметры подключения](https://yandex.cloud/ru/docs/storedoc/quickstart) · [Привязка Lockbox](https://yandex.cloud/ru/docs/lockbox/operations/serverless/functions)

### Сборка ZIP

Из каталога `receiver` выполните:

```sh
python -B build_cloud_zip.py receiver-gmail-ymq-v1.zip
```

В редакторе Cloud Functions выберите источник кода **ZIP-архив**, загрузите архив и сохраните новую версию. Для переменных `GOOGLE_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` и `RECEIVER_STOREDOC_PASSWORD` используйте раздел **Секреты Yandex Lockbox**.

## Проверка запуска

1. Выберите фильтр на одно известное письмо с одним вложением в изолированной тестовой базе. Вызовите функцию с `{}`. Ожидаемые счётчики — `storedoc_enabled: true`, `files_verified: 1`, `receipts_written: 1`, `sources_written: 1`.
2. Вызовите функцию ещё раз с тем же фильтром. Ожидаемые счётчики — `messages_skipped: 1`, `files_read: 0`, `receipts_written: 0`, `sources_written: 0`.
3. Убедитесь, что `sources.receipt_id` совпадает с `receipts._id`, а `sources.file.sha256` соответствует хэшу сохранённого объекта из события `storage_attachment_verified`.

Стоп-слова учитываются в счётчике `messages_filtered`, мелкие изображения — в `files_filtered`. Событие `gmail_message_filtered` указывает заголовок, где сработал фильтр. Событие `gmail_small_image_skipped` показывает размеры изображения. Зарегистрированное письмо пропускается при повторном запуске.

## Просмотр записей

При включённой опции **Доступ из WebSQL** откройте кластер в консоли и выберите **WebSQL → подключение → automationdocs**. Для регулярного просмотра используйте пользователя с ролью `read` на этой базе. В `sources` поле `receipt_id` связывает вложение с `receipts._id`, а `file.object_key` содержит ключ оригинала в бакете. [Просмотр через WebSQL](https://yandex.cloud/ru/docs/storedoc/operations/websql)

Журнал содержит идентификаторы писем, метаданные файлов и сведения об ошибках. Тело письма сохраняется в StoreDoc. Запуск по расписанию требует отдельного таймерного триггера в Cloud Functions.
