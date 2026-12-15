# Метрики AutomationDocs

Python 3.14, Yandex Cloud Functions. Обычные сборки не меняются. Запускайте из корня репозитория в отдельном виртуальном окружении. Для каждого запуска сборки укажите новый каталог.

```powershell
python -m pip install -r metrics/requirements.txt
python -B -m unittest discover -s metrics
python -B metrics/build.py dist-monium
```

Сборка использует штатные списки файлов. В ZIP добавляются зависимости SDK и код измерения вокруг исходного handler. Тест сериализации перехватывает HTTP локально. Он не подтверждает доставку.

| Архив | Точка входа | service по умолчанию |
| --- | --- | --- |
| receiver-gmail.zip | receiver.handler | receiver-gmail |
| ocr-storedoc.zip | storedoc_ocr.handler | ocr-storedoc |
| document-analyzer.zip | document_analyzer.handler | document-analyzer |

## Подключение после согласования запуска

1. В Monium откройте Настройки → Ключи приложений проекта `folder__b1gd9tpkukf0o2iqbrb6`. Используйте сохранённый ключ с областью METRICS. При его отсутствии администратор проекта создаёт ключ только для метрик и сразу сохраняет значение в Lockbox. Не вставляйте секрет в команды, файлы и ZIP.
2. Создайте новую версию каждой функции с соответствующим ZIP и штатной точкой входа. Сохраните параметры среды, сервисные аккаунты, привязки и метки. Привяжите поле секрета Lockbox к MONIUM_APP_KEY. Для доступа к секрету может потребоваться отдельное согласование прав. Учитывайте, что триггеры с тегом $latest могут сразу начать вызывать новую версию.
3. Проверьте доступ функции к ingest.monium.yandex.cloud по HTTPS. По [спецификации Monium](https://yandex.cloud/ru/docs/monium/collector/otlp-protocol) используется Application-Key для ключа приложения и x-monium-project. Отправляется только OTLP HTTP/protobuf на /otlp/v1/metrics. Нет Collector, фонового потока и отправки логов или трасс.
4. Запишите время UTC и версию перед следующим реальным вызовом каждой функции. Дождитесь штатного приёма вложения, OCR и анализа. Не повторяйте обработку ради теста. В Monium откройте Метрики и выберите окно с момента запуска. Пример селектора для первой функции

```
{project="folder__b1gd9tpkukf0o2iqbrb6",cluster="default",service="receiver-gmail",name="automationdocs.invocations"}
```

Повторите для всех трёх service и метрик. Учитывайте фактические OTEL_RESOURCE_ATTRIBUTES и OTEL_SERVICE_NAME. Явный service приоритетнее service.name, cluster по умолчанию default. Зафиксируйте новые точки, время и метки по каждому источнику. Если вызова не было, подтверждение отложите.

## Интерпретация

- automationdocs.invocations — завершившиеся вызовы, включая исключения.
- automationdocs.errors — исключения, ответы HTTP 4xx/5xx или failed в status, analysis_status, result. Вложенные частичные отказы не считаются.
- automationdocs.duration — гистограмма времени обработчика в мс до экспорта. Проверьте также automationdocs.duration.count и automationdocs.duration.sum.

Монотонные дельта-счётчики Monium преобразует в RATE. Это показатели приложения, они не учитывают аварийно прерванные вызовы. Экспорт синхронный, добавляет задержку. Тайм-аут сокета 1 с, при известных остатках времени до 3 с отправка пропускается. Сбой экспорта не повторяет обработку сообщения. Без MONIUM_APP_KEY активен исходный обработчик. Для отката верните прежнюю версию.
