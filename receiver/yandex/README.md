# Receiver — пилот Gmail в Yandex Cloud

Один запуск читает выбранные письма Gmail и скачивает байты вложений. Программа сверяет размер с метаданными Gmail и считает SHA‑256. Результат выводится структурированными событиями в журнал запуска. Вложения обрабатываются в памяти.

Запуск с настроенным бакетом сохраняет оригиналы в Yandex Object Storage и сверяет SHA‑256 скачанной обратно копии. Учёт поступлений в базе относится к следующему этапу.

## Настройки

| Переменная | Значение |
| --- | --- |
| `GOOGLE_CLIENT_ID` | ID OAuth-клиента Google с включённым Gmail API. |
| `GOOGLE_CLIENT_SECRET` | Секрет OAuth-клиента. |
| `GMAIL_REFRESH_TOKEN` | Refresh token рабочего аккаунта для области `https://www.googleapis.com/auth/gmail.readonly`. |
| `RECEIVER_GMAIL_ACCOUNT` | Ожидаемый адрес Gmail. Перед чтением сверяется с подключённым аккаунтом. |
| `RECEIVER_GMAIL_QUERY` | Дополнительный фильтр Gmail. Для пилота удобно указать фильтр на одно известное письмо. `has:attachment` добавляется автоматически. |
| `RECEIVER_STORAGE_BUCKET` | Имя бакета. Если пусто, действует проверка только Gmail (в ответе `storage_enabled: false`). |
| `RECEIVER_LIMIT` | Число писем в одном ручном вызове. По умолчанию 1. |

Передайте секрет OAuth и refresh token через [Yandex Lockbox](https://yandex.cloud/ru/docs/lockbox/operations/serverless/functions).

## Ручной прогон в Cloud Functions

1. Упакуйте `receiver.py` и `requirements.txt` в ZIP-архив. Оба файла должны лежать в корне архива. Cloud Functions установит зависимости из `requirements.txt` при сборке. [Зависимости Python](https://yandex.cloud/ru/docs/functions/lang/python/dependencies)
2. Создайте закрытую функцию `receiver-gmail-pilot`. В редакторе версии выберите **Python 3.14**, источник **ZIP-архив**, точку входа **`receiver.handler`**, память **512 МБ** и тайм-аут **120 секунд** для первого письма. Назначьте сервисный аккаунт с правом чтения нужных секретов Lockbox. Передайте настройки Gmail из таблицы выше. [Создание функции на Python](https://yandex.cloud/ru/docs/functions/quickstart/create-function/python-function-quickstart)
3. На вкладке **Тестирование** вызовите функцию с входными данными `{}`. В ответе будут статус и счётчики писем и вложений. Имена файлов, размеры и SHA‑256 смотрите в журнале. Повторный запуск с тем же фильтром повторно прочитает письмо, поскольку на этом этапе учёта в базе нет.

В ответе функции возвращаются только счётчики и статус. Размер вложений не занимает лимит JSON-ответа, но учитывается в потреблении памяти при скачивании. Для пилота достаточно ручного вызова.

## Сохранение в Object Storage

1. Создайте закрытый бакет. В **правах доступа к самому бакету** назначьте сервисному аккаунту функции роль `storage.uploader`. Она позволяет загрузить файл и прочитать его для проверки. [Роли Object Storage](https://yandex.cloud/ru/docs/storage/security/)
2. В редакторе `receiver-gmail` укажите `RECEIVER_STORAGE_BUCKET` со значением имени бакета и сохраните новую версию. Функция использует IAM-токен выбранного сервисного аккаунта из контекста вызова. [Контекст Python](https://yandex.cloud/ru/docs/functions/lang/python/context) · [Аутентификация S3](https://yandex.cloud/ru/docs/storage/api-ref/authentication)
3. Вызовите новую версию с `{}`. Проверьте `storage_enabled: true`, `files_verified: 1` и `storage_failures: 0` в ответе для теста с одним вложением. В журнале `storage_attachment_verified` содержит ключ объекта, `sha256_source` и `sha256_saved`. Повторный запуск с тем же письмом должен вернуть `reused: true` в журнале.

Ключ имеет формат `gmail/{message_id}/{номер}-{имя_файла}`. Номер вложения начинается с `0001`. Ключ привязан к одному настроенному почтовому ящику. Загрузка использует `If-None-Match: *`, поэтому существующий объект не перезаписывается. После загрузки или ответа HTTP 412 функция считывает байты объекта, сравнивает размер и SHA‑256 с исходным вложением. При расхождении вызов возвращает ошибку, а объект остаётся в бакете для разбора. [Условная загрузка объекта](https://yandex.cloud/ru/docs/storage/s3/api-ref/object/upload)

## Вариант запуска в Serverless Containers

1. Соберите образ из `receiver/yandex` и опубликуйте его в Yandex Container Registry.
2. Создайте закрытый контейнер с ревизией в режиме `task`, нулём подготовленных экземпляров и лимитом одного письма. Установите тайм-аут 300 секунд. [Параметры ревизии](https://yandex.cloud/en/docs/cli/cli-ref/serverless/cli-ref/container/revision/deploy)
3. Вызовите контейнер вручную. Сверьте ID письма и контрольную сумму вложения с ожидаемыми значениями. Таймер пока не требуется. Повторный запуск с тем же фильтром повторно прочитает письмо, поскольку на этом этапе учёта в базе нет.

Ожидаемые события в журнале:

```json
{"event":"gmail_message_read","message_id":"example-id","attachment_count":1}
{"event":"gmail_attachment_read","message_id":"example-id","filename":"example.pdf","mime_type":"application/pdf","size_bytes":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
{"event":"gmail_pilot_complete","messages_matched":1,"messages_failed":0,"files_read":1,"files_failed":0,"storage_enabled":false,"files_verified":0,"storage_failures":0}
```

Полный текст письма, токены и содержимое вложений в журнал не передаются. Ошибки чтения письма или вложения отражаются отдельным событием и неуспешным статусом запуска. Cloud Functions возвращает HTTP 502 с итогом при ошибке. В режиме `task` код программы передаётся в заголовке `X-Task-Exit-Code`. [Режимы контейнера](https://yandex.cloud/ru/docs/serverless-containers/concepts/container)
