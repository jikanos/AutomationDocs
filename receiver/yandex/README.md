# Receiver — пилот Gmail в Yandex Serverless Containers

Один запуск читает выбранные письма Gmail и скачивает байты вложений. Программа сверяет размер с метаданными Gmail и считает SHA‑256. Результат выводится структурированными событиями в журнал контейнера. Вложения обрабатываются в памяти.

Первый пилот проверяет только чтение Gmail. Запись оригиналов в Yandex Object Storage и учёт в базе подключаются следующим этапом.

## Настройки

| Переменная | Значение |
| --- | --- |
| `GOOGLE_CLIENT_ID` | ID OAuth-клиента Google с включённым Gmail API. |
| `GOOGLE_CLIENT_SECRET` | Секрет OAuth-клиента. |
| `GMAIL_REFRESH_TOKEN` | Refresh token рабочего аккаунта для области `https://www.googleapis.com/auth/gmail.readonly`. |
| `RECEIVER_GMAIL_ACCOUNT` | Ожидаемый адрес Gmail. Перед чтением сверяется с подключённым аккаунтом. |
| `RECEIVER_GMAIL_QUERY` | Дополнительный фильтр Gmail. Для пилота удобно указать фильтр на одно известное письмо. `has:attachment` добавляется автоматически. |
| `RECEIVER_LIMIT` | Число писем в одном ручном вызове. По умолчанию 1. |

Передайте секрет OAuth и refresh token через [Yandex Lockbox](https://yandex.cloud/ru/docs/serverless-containers/operations/lockbox-secret-transmit).

## Ручной прогон

1. Соберите образ из `receiver/yandex` и опубликуйте его в Yandex Container Registry.
2. Создайте закрытый контейнер с ревизией в режиме `task`, нулём подготовленных экземпляров и лимитом одного письма. Установите тайм-аут 300 секунд. [Параметры ревизии](https://yandex.cloud/en/docs/cli/cli-ref/serverless/cli-ref/container/revision/deploy)
3. Вызовите контейнер вручную. Сверьте ID письма и контрольную сумму вложения с ожидаемыми значениями. Таймер пока не требуется. Повторный запуск с тем же фильтром повторно прочитает письмо, поскольку на этом этапе учёта в базе нет.

Ожидаемые события в журнале:

```json
{"event":"gmail_message_read","message_id":"example-id","attachment_count":1}
{"event":"gmail_attachment_read","message_id":"example-id","filename":"example.pdf","mime_type":"application/pdf","size_bytes":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
{"event":"gmail_pilot_complete","messages_matched":1,"messages_failed":0,"files_read":1,"files_failed":0}
```

Полный текст письма, токены и содержимое вложений в журнал не передаются. Ошибки чтения письма или вложения отражаются отдельным событием и ненулевым кодом завершения. В режиме `task` код программы передаётся в заголовке `X-Task-Exit-Code`. [Режимы контейнера](https://yandex.cloud/ru/docs/serverless-containers/concepts/container)
