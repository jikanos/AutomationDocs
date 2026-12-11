# Receiver Gmail в Yandex Cloud Functions

`receiver-gmail` развёрнут как функция **Yandex Cloud Functions**. При вызове функция принимает письма из одного ящика Gmail. Оригиналы вложений хранятся в Object Storage, учёт поступлений и материалов ведётся в Yandex StoreDoc. Эта схема рассчитана на новую облачную базу. Импорт прежнего архива выполняется отдельным этапом.

## Порядок приёма

1. Получить очередную страницу идентификаторов писем и разом проверить их в `receipts`. Письма с уже зарегистрированным `message_id` пропускаются до чтения письма и скачивания вложений.
2. Проверить заголовки по списку стоп-слов. При совпадении учесть письмо в `receipts` без скачивания вложений и записей в `sources`.
3. Скачать именованные вложения. Для изображений проверить размер в пикселях. Если хотя бы одна сторона меньше 200 пикселей, пропустить изображение. Если размеры определить не удалось, записать событие `gmail_image_dimensions_unknown` и сохранить вложение по обычным правилам. Сохранить прошедшие отбор вложения по ключу `gmail/{message_id}/{номер}-{имя_файла}`. Если объект уже существует, использовать его для проверки. Скачать сохранённую копию и сверить размер и SHA‑256 с исходными байтами Gmail.
4. После успешной проверки всех прошедших отбор вложений одной транзакцией записать поступление и по одному материалу на вложение. Внутри транзакции повторно проверить `message_id`, выделить идентификаторы и записать `receipts` и `sources`. Транзакция охватывает записи и счётчики в StoreDoc. При сбое уже загруженные объекты остаются в бакете. При повторном запуске функция сверяет их заново по тем же ключам.

## Коллекции StoreDoc

| Коллекция | Поля |
| --- | --- |
| `receipts` | Числовой `_id`, `origin` со значением `gmail`, `message_id`, `subject`, `from`, массивы `to` и `cc`, `body`, BSON-даты `received_at` и `processed_at`. |
| `sources` | Числовой `_id`, ссылка `receipt_id`, объект `file` с полями `filename`, `mime_type`, `size_bytes`, `sha256`, `bucket`, `object_key` и, при наличии, `version_id`. |
| `counters` | Два документа с `_id` равным `receipts` и `sources`. Поле `sequence` выдаёт отдельную последовательность числовых ID для каждой коллекции. |

Частичный уникальный индекс `receipts(origin, message_id)` применяется к записям со строковым идентификатором письма. У `sources` есть индексы по `receipt_id` и `file.sha256`. Приложение создаёт индексы и начальные счётчики при подключении к новой базе. Наличие записи в `receipts` означает, что приём закончен. Письмо без прошедших отбор вложений регистрируется без связанных материалов.

## Настройка Cloud Functions

Создайте приватный нешардированный кластер `automationdocs` с набором реплик, пустой базой `automationdocs` и отдельным пользователем `receiver_gmail` с ролью `readWrite` на эту базу. Укажите общую VPC для кластера и функции. В группе безопасности, назначенной кластеру, проверьте доступ функции по TCP 27018 из диапазона `198.19.0.0/16`. Если существующее правило уже разрешает этот трафик, дополнительное правило для подключения не требуется. Сети функции нужны подсети во всех зонах доступности и исходящий HTTPS к Gmail и Object Storage. [Создание кластера](https://yandex.cloud/ru/docs/storedoc/operations/cluster-create) · [Сеть Cloud Functions](https://yandex.cloud/ru/docs/functions/concepts/networking) · [Подключение к StoreDoc](https://yandex.cloud/ru/docs/storedoc/operations/connect/)

| Настройка | Значение |
| --- | --- |
| `RECEIVER_STOREDOC_HOSTS` | FQDN хостов с портом через запятую, например `host1.mdb.yandexcloud.net:27018,host2.mdb.yandexcloud.net:27018`. |
| `RECEIVER_STOREDOC_DATABASE` | `automationdocs`. |
| `RECEIVER_STOREDOC_USER` | `receiver_gmail`. |
| `RECEIVER_STOREDOC_PASSWORD` | Привязка ключа с паролем из текущей версии секрета пользователя `receiver_gmail` в Lockbox. Сервисному аккаунту функции нужна роль `lockbox.payloadViewer` на этот секрет. |
| `RECEIVER_STORAGE_BUCKET` | Имя закрытого бакета для оригиналов. На бакете сервисному аккаунту функции нужна роль `storage.uploader`. |
| `GOOGLE_CLIENT_ID` | ID OAuth-клиента Google с включённым Gmail API. |
| `GOOGLE_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` | Привязки существующего секрета Gmail в Lockbox. |
| `RECEIVER_GMAIL_ACCOUNT` | Адрес настроенного ящика. Функция сверяет адрес с Gmail перед приёмом. |
| `RECEIVER_GMAIL_QUERY` | Дополнительный фильтр Gmail. `has:attachment` добавляется автоматически. |
| `RECEIVER_GMAIL_STOP_WORDS` | Список слов, фраз и точных адресов через точку с запятой или перенос строки. Пример: `рассылка;не архивировать;robot@example.com`. Проверяются тема и заголовки From, To, Cc, Reply-To и Bcc без учёта регистра. Пустое значение отключает проверку. |
| `RECEIVER_LIMIT`, `RECEIVER_MAX_PAGES` | Лимит новых писем за запуск, по умолчанию 1. Лимит страниц поиска, по умолчанию 10. Увеличьте лимит страниц или сузьте запрос, если в ответе `scan_truncated: true`. |

Подключение к StoreDoc использует TLS с проверкой имени хоста и доверенным корневым сертификатом `RootCA.pem` из официальной документации Yandex Cloud. ZIP содержит `receiver.py`, `requirements.txt` и `RootCA.pem` в корне. Для функции задайте Python 3.14, точку входа `receiver.handler`, 512 МБ и тайм-аут 120 секунд. При отсутствии всех настроек StoreDoc доступны прежние режимы проверки Gmail и Object Storage. [Сертификат и параметры подключения](https://yandex.cloud/ru/docs/storedoc/quickstart) · [Привязка Lockbox](https://yandex.cloud/ru/docs/lockbox/operations/serverless/functions)

### Сборка ZIP

Из каталога `receiver/yandex` выполните:

```sh
python -m zipfile -c receiver-cloud-function.zip receiver.py requirements.txt RootCA.pem
```

В редакторе Cloud Functions выберите источник кода **ZIP-архив**, загрузите архив и сохраните новую версию. Для переменных `GOOGLE_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` и `RECEIVER_STOREDOC_PASSWORD` используйте раздел **Секреты Yandex Lockbox**.

## Проверка запуска

1. Выберите фильтр на одно известное письмо с одним вложением в новой базе. Вызовите функцию с `{}`. Ожидаемые счётчики — `storedoc_enabled: true`, `files_verified: 1`, `receipts_written: 1`, `sources_written: 1`.
2. Вызовите функцию ещё раз с тем же фильтром. Ожидаемые счётчики — `messages_skipped: 1`, `files_read: 0`, `receipts_written: 0`, `sources_written: 0`.
3. Убедитесь, что `sources.receipt_id` совпадает с `receipts._id`, а `sources.file.sha256` соответствует хэшу сохранённого объекта из события `storage_attachment_verified`.

В облаке проверен StoreDoc 8.0 с одним хостом. Первый вызов подтвердил запись поступления и материала, а повторный вызов пропустил зарегистрированное письмо и обработал следующее. `RECEIVER_LIMIT` ограничивает число новых писем за вызов.

Стоп-слова учитываются в счётчике `messages_filtered`, мелкие изображения — в `files_filtered`. Событие `gmail_message_filtered` указывает заголовок, где сработал фильтр. Событие `gmail_small_image_skipped` показывает размеры изображения. Зарегистрированное письмо пропускается при повторном запуске.

## Просмотр записей

При включённой опции **Доступ из WebSQL** откройте кластер в консоли и выберите **WebSQL → подключение → automationdocs**. Для регулярного просмотра используйте пользователя с ролью `read` на этой базе. В `sources` поле `receipt_id` связывает вложение с `receipts._id`, а `file.object_key` содержит ключ оригинала в бакете. [Просмотр через WebSQL](https://yandex.cloud/ru/docs/storedoc/operations/websql)

Журнал содержит идентификаторы писем, метаданные файлов и сведения об ошибках. Тело письма сохраняется в StoreDoc. Запуск каждые 15 минут требует отдельного таймерного триггера в Cloud Functions.
