# Receiver — Yandex Serverless Containers

Этот обработчик реализует приём Gmail → Google Drive → MongoDB по [алгоритму Receiver](../AGENT.md) и [схеме базы](../DATABASE.md). Один запуск обрабатывает ограниченное число писем. Для каждого принятого вложения создаётся отдельный `sources`, а `receipts` создаётся после проверки всех принятых копий. Ошибка сохраняет материалы, уже записанные в соответствии с алгоритмом Receiver.

## Подключения

| Переменная | Значение |
| --- | --- |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | OAuth-клиент Google. Оба токена ниже выдаются этому клиенту. |
| `GMAIL_REFRESH_TOKEN` | Токен рабочего аккаунта Gmail с доступом `gmail.readonly`. |
| `DRIVE_REFRESH_TOKEN` | Токен Google Drive с доступом к архиву и правами на создание папок и файлов. Код запрашивает область `drive` для существующей корневой папки. |
| `RECEIVER_MONGODB_URI` | Строка подключения к Atlas. |
| `RECEIVER_DATABASE`, `RECEIVER_DRIVE_ROOT_ID` | Имя базы и ID корневой папки архива. |
| `RECEIVER_GMAIL_ACCOUNT` | Ожидаемый адрес аккаунта, сверяется через Gmail API. |
| `RECEIVER_GMAIL_QUERY` | Дополнительный фильтр Gmail с датой начала обработки. Для первого прогона сузьте его до одного известного письма. `has:attachment` добавляется в коде. |
| `RECEIVER_STOP_WORDS` | Стоп-слова и адреса, по одному на строку. По умолчанию список пуст. |
| `RECEIVER_LIMIT`, `RECEIVER_MAX_PAGES` | Лимиты на новые письма и страницы поиска за запуск. По умолчанию 1 письмо и 10 страниц. |
| `RECEIVER_WRITE_ENABLED` | Запись включается значением `true`. По умолчанию выполняется чтение и сверка исходных вложений Gmail. |

Токены, секрет OAuth и URI Atlas передаются через [Yandex Lockbox](https://yandex.cloud/ru/docs/serverless-containers/operations/lockbox-secret-transmit). Контейнеру нужен сетевой доступ к Google API и к Atlas по правилам сети Atlas. В Atlas должны существовать счётчики `receipts`, `sources` и обязательный частичный уникальный индекс `receipt_gmail_message_id_unique`. Сервисная учётная запись приложения записывает результаты и держит временную блокировку по почтовому аккаунту в `receiver_locks`.

## Пилот

1. Соберите образ из каталога `receiver/yandex` и отправьте его в Yandex Container Registry.
2. Создайте закрытый контейнер и ревизию в режиме `task`, с таймаутом **300 секунд**, максимальным параллелизмом экземпляра 1 и нулём подготовленных экземпляров. Например, к команде развёртывания добавьте:

   ```bash
   yc serverless container revision deploy \
     --container-name receiver \
     --image "$RECEIVER_IMAGE" \
     --service-account-id "$RECEIVER_SERVICE_ACCOUNT" \
     --runtime task --execution-timeout 300s --concurrency 1 --min-instances 0 \
     --memory 1GB --cores 1
   ```

   При создании ревизии передайте параметры таблицы и подключения из Lockbox. Сервисному аккаунту ревизии нужны права на чтение секретов и Docker-образа. [Параметры ревизии](https://yandex.cloud/en/docs/cli/cli-ref/serverless/cli-ref/container/revision/deploy)
3. Вызовите контейнер вручную при выключенной записи. В журнале проверьте `dry_run_message`: ID ожидаемого письма, имена вложений и SHA‑256. Режим чтения не меняет счётчики, базу и Drive.
4. Для проверки записи остановите прежнее запланированное задание Receiver с той же конфигурацией. Включите запись в новой ревизии при фильтре на одно письмо. Проверьте `receipt_published`: запись `receipts`, связанные `sources`, файлы Drive и SHA‑256. Второй вызов с тем же фильтром должен пропустить письмо. Блокировку Atlas используют экземпляры этого обработчика, поэтому старое задание важно остановить до переключения.
5. После сквозной проверки верните рабочий фильтр и подключите [таймер](https://yandex.cloud/ru/docs/serverless-containers/operations/timer-create) с выражением `0/15 * ? * * *` (каждые 15 минут UTC). Сервисному аккаунту таймера нужно разрешение на вызов контейнера. Для контроля ошибок используйте события `message_failed` и `receiver_failed` в журнале. В режиме `task` код завершения программы передаётся в заголовке `X-Task-Exit-Code`. [Режимы контейнера](https://yandex.cloud/ru/docs/serverless-containers/concepts/container)
