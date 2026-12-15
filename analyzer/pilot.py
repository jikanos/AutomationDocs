"""Local smoke test. Only the fictional three-page fixture can be sent by this command."""

import argparse
import getpass
import json
import sys
import warnings
from decimal import Decimal

from analyzer_core.ai_studio import MODEL, analyze
from analyzer_core.contract import ContractError

SAMPLE = {
    "_id": 1,
    "model": "page",
    "page_count": 3,
    "pages": [
        {"fullText": "Договор оказания услуг № 17/26 от 14 декабря 2026 г.\n"
                     "АНО «Де-Фриз» (Заказчик) и ООО Ромашка (Исполнитель) заключили настоящий договор.\n"
                     "1. Исполнитель оказывает услуги доставки. 2. Стоимость услуг 500 руб.\nСтраница 1 из 2."},
        {"fullText": "3. Реквизиты и подписи сторон\nЗаказчик — АНО «Де-Фриз»\n"
                     "Исполнитель — ООО Ромашка\nСтраница 2 из 2."},
        {"fullText": "Акт оказанных услуг\nОснование — договор № 17/26 от 14.12.2026.\n"
                     "Услуга | Количество | Цена | Сумма\nДоставка | 1 | 500 | 500\n"
                     "Услуги оказаны полностью. Стороны претензий не имеют."},
    ],
}

def estimated_rubles(usage):
    """AI Studio rates per 1,000 tokens. Cached input is part of the prompt."""
    prompt, output = usage.get("inputTextTokens"), usage.get("completionTokens")
    if prompt is None or output is None:
        return None
    cached = usage.get("cachedTokens") or 0
    if not 0 <= cached <= prompt:
        cached = 0
    return ((prompt - cached) * Decimal("0.30") + cached * Decimal("0.075")
            + output * Decimal("0.50")) / 1000


def check_sample(analysis):
    docs = analysis["documents"]
    if [(d["from"], d["to"]) for d in docs] != [(1, 2), (3, 3)]:
        return ["границы документов"]
    contract, act = docs
    party = (contract["counterparty"] or "").casefold()
    checks = [
        ("виды документов", (contract["type"], act["type"]) == ("contract", "act")),
        ("дата договора", contract["document_date"] == "2026-12-14"),
        ("контрагент договора", "ооо" in party and "ромашка" in party and "фриз" not in party),
        ("дата акта должна быть пустой", act["document_date"] is None),
        ("контрагент акта должен быть пустым", act["counterparty"] is None),
        ("содержимое договора", contract["content_type"] == "text"),
        ("таблица в акте", act["content_type"] == "mixed" and act["table_pages"] == [3]),
    ]
    return [label for label, passed in checks if not passed]


def read_api_key():
    while True:
        value = getpass.getpass("API key: ", echo_char="*").strip()
        if not value:
            return ""
        if value == "\x16":
            print("Ctrl+V не вставил текст. Вставьте ключ правой кнопкой мыши или Shift+Insert.")
            continue
        if value.lower().startswith("api-key "):
            value = value[8:].strip()
        if value and value.isascii() and value.isprintable() and " " not in value:
            return value
        print("Есть пробелы, управляющие или нелатинские символы. Скопируйте только секретную часть ключа.")
        print("Запрос ещё не отправлен. Повторите ввод или нажмите Enter для отмены.")


def main():
    parser = argparse.ArgumentParser(description="Проверка Document Analyzer на трёх вымышленных страницах.")
    parser.add_argument("--folder-id", required=True, help="Идентификатор каталога Yandex Cloud")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Откройте интерактивный терминал для скрытого ввода ключа.")
    print(f"Один платный запрос к {MODEL} с вымышленным договором и актом. StoreDoc не используется.")
    print("Введите API-ключ для отправки. Пустая строка отменит запрос.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = read_api_key()
        if not key:
            print("Запрос отменён.")
            return 0
        analysis, usage = analyze(SAMPLE, args.folder_id, key)
    except (getpass.GetPassWarning, KeyboardInterrupt, EOFError):
        print("\nПроверка прервана.")
        return 1
    except ContractError as exc:
        print(f"Проверка не прошла ({exc.code}).")
        return 1
    cost = estimated_rubles(usage)
    if cost is not None:
        print(f"Токены на входе {usage['inputTextTokens']}, на выходе {usage['completionTokens']}. "
              f"Оценка стоимости {cost:.2f} руб.")
    print(json.dumps(analysis, ensure_ascii=False, indent=2))
    differences = check_sample(analysis)
    if differences:
        print("Проверьте расхождения — " + ", ".join(differences))
        return 2
    print("Границы, типы, даты, контрагенты и таблицы совпали с образцом.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
