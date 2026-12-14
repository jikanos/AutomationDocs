# Приёмщик Gmail

Приёмщик работает в Yandex Cloud Functions. Он читает письма одного ящика Gmail, отбирает вложения, сохраняет оригиналы в Object Storage и регистрирует поступления в StoreDoc.

- [Код функции](yandex/receiver.py) и [модули](yandex/receiver_core/)
- [Настройка, сборка ZIP и проверка](yandex/README.md)
- [Коллекции, индексы и ключи объектов](DATABASE.md)
- [Инструкции для разработки](AGENT.md)

Для сборки используйте каталог `receiver/yandex`. Точка входа — `receiver.handler`. Публикация кода в Git и настройка триггера Cloud Functions выполняются отдельно.
