"""Input text and output contract for one document analysis request."""

import json
import re
from pathlib import Path

from .filenames import pdf_filename, valid_date

CATEGORIES = json.loads(Path(__file__).with_name("document_types.json").read_text(encoding="utf-8"))
CATEGORY_BY_TYPE = {kind: category for category, group in CATEGORIES.items() for kind in group["types"]}
DOCUMENT_TYPES = (*CATEGORY_BY_TYPE, "other")
CONTENT_TYPES = ("text", "table", "mixed")


class ContractError(ValueError):
    """Raise only fixed error codes. OCR text and model replies are private."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _object(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


_DOCUMENT = _object(**{
    "from": {"type": "integer"},
    "to": {"type": "integer"},
    "type": {"type": ["string", "null"], "enum": [*DOCUMENT_TYPES, None]},
    "title": {"type": ["string", "null"]},
    "counterparty": {"type": ["string", "null"]},
    "document_date": {"type": ["string", "null"]},
    "content_type": {"type": "string", "enum": list(CONTENT_TYPES)},
    "table_pages": {"type": "array", "items": {"type": "integer"}},
})
_REVIEW = _object(
    pages={"type": "array", "items": {"type": "integer"}},
    reason={"type": "string"},
)
ANALYSIS_SCHEMA = _object(
    documents={"type": "array", "items": _DOCUMENT},
    review_items={"type": "array", "items": _REVIEW},
)


def _children(parent, key):
    children = parent.get(key, [])
    if not isinstance(children, list) or any(not isinstance(item, dict) for item in children):
        raise ContractError("invalid_ocr_structure")
    return children


def _text(item, key="text"):
    value = item.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ContractError("invalid_ocr_text")
    return value


def _page_text(page):
    for key in ("fullText", "full_text"):
        text = _text(page, key)
        if text.strip():
            return text

    lines = []
    for block in _children(page, "blocks"):
        for line in _children(block, "lines"):
            text = _text(line)
            if not text.strip():
                text = " ".join(_text(word) for word in _children(line, "words"))
            lines.append(text)
    return "\n".join(lines) if lines else _text(page, "fullText") or _text(page, "full_text")


def extract_pages(pages: list[dict]) -> list[dict]:
    if not isinstance(pages, list) or not pages or any(not isinstance(p, dict) for p in pages):
        raise ContractError("invalid_ocr_pages")
    return [{"page": i, "text": _page_text(page)} for i, page in enumerate(pages, 1)]


def _check_fields(value, schema):
    if not isinstance(value, dict) or value.keys() != schema["properties"].keys():
        raise ContractError("invalid_fields")


def _page_number(value, first, last):
    # bool is an int subclass in Python but not an integer page number.
    return type(value) is int and first <= value <= last


def _review_pages(items, count):
    if not isinstance(items, list):
        raise ContractError("invalid_review_items")
    reviewed = set()
    for item in items:
        _check_fields(item, _REVIEW)
        numbers = item["pages"]
        if not isinstance(numbers, list) or not numbers or not all(
            _page_number(number, 1, count) for number in numbers
        ):
            raise ContractError("invalid_review_pages")
        if not isinstance(item["reason"], str) or not item["reason"].strip():
            raise ContractError("invalid_review_reason")
        reviewed.update(numbers)
    return reviewed


def validate_analysis(answer: dict, pages: list[dict]) -> None:
    """Check a model reply against the numbered pages without rewriting it."""
    _check_fields(answer, ANALYSIS_SCHEMA)
    if not isinstance(pages, list) or not pages:
        raise ContractError("invalid_pages")
    count = len(pages)
    reviewed = _review_pages(answer["review_items"], count)
    for i, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or not _page_number(page.get("page"), i, i)
                or not isinstance(page.get("text"), str)):
            raise ContractError("invalid_pages")
        if not page["text"].strip() and i not in reviewed:
            raise ContractError("blank_page_without_review")

    documents = answer["documents"]
    if not isinstance(documents, list) or not documents:
        raise ContractError("invalid_documents")
    expected = 1
    for doc in documents:
        _check_fields(doc, _DOCUMENT)
        first, last = doc["from"], doc["to"]
        if not _page_number(first, expected, expected) or not _page_number(last, first, count):
            raise ContractError("invalid_range")
        expected = last + 1
        if doc["type"] is None:
            if reviewed.isdisjoint(range(first, last + 1)):
                raise ContractError("unknown_type_without_review")
        elif doc["type"] not in DOCUMENT_TYPES:
            raise ContractError("invalid_document_type")
        for key in ("title", "counterparty"):
            value = doc[key]
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ContractError(f"invalid_{key}")
        if not valid_date(doc["document_date"]):
            raise ContractError("invalid_document_date")
        if doc["content_type"] not in CONTENT_TYPES:
            raise ContractError("invalid_content_type")
        numbers = doc["table_pages"]
        if not isinstance(numbers, list) or not all(_page_number(n, first, last) for n in numbers):
            raise ContractError("invalid_table_pages")
        if numbers != sorted(set(numbers)) or bool(numbers) != (doc["content_type"] != "text"):
            raise ContractError("invalid_table_pages")

    if expected != count + 1:
        raise ContractError("incomplete_coverage")


# OCR sometimes splits a quoted date across several lines or loses punctuation.
_REFERENCE_DATE = re.compile(
    r"^\s*(?:\d+\s+)?приложение\b.{0,32}?\bк\s+(?:государственному\s+)?"
    r"(?:контракту|договору)\s+(?:№\s*\S+\s+)?от\s*[«\"]?\s*(\d{1,2})"
    r"[\s.»\"/-]+(\d{1,2})[\s./-]+(\d{4})\b", re.IGNORECASE | re.DOTALL,
)


def _review_flags(doc, pages):
    """Report a page range, a reason and a pattern for an equivalent model review."""
    numbers = range(doc["from"], doc["to"] + 1)
    if doc["type"] == "other":
        yield (numbers, "Вид документа отсутствует в справочнике. Проверьте классификацию.",
               r"\b(?:вид|тип)\s+документа\b|классификац|справочник|\bother\b")

    if doc["type"] in ("act", "handover_act"):
        text = "\n".join(pages[n - 1]["text"] for n in numbers)
        # Two unfilled party names are stronger evidence than blank signature lines.
        forms = re.findall(r"наименование\s+или\s+ф\.?\s*и\.?\s*о\.?", text, re.IGNORECASE)
        if len(forms) >= 2 and re.search(r"\bименуем\s*_+", text, re.IGNORECASE):
            yield (numbers, "Похоже на незаполненный бланк акта. Проверьте стороны и дату акта.",
                   r"бланк|шаблон|образец акта|незаполненн")

    if doc["document_date"]:
        match = _REFERENCE_DATE.match(pages[doc["from"] - 1]["text"][:200])
        if match:
            day, month, year = map(int, match.groups())
            if doc["document_date"] == f"{year:04}-{month:02}-{day:02}":
                yield ([doc["from"]], "Дата приложения совпала с датой договора в шапке. Проверьте собственную дату.",
                       r"дат[а-я]* (?:приложения|договора|контракта)")

    if doc["type"] == "price_justification":
        for n in numbers:
            if n in doc["table_pages"]:
                continue
            text = pages[n - 1]["text"]
            # Repeated row labels plus a separate total can survive a flattened two-column table.
            if (len(re.findall(r"(?im)^\s*обоснование\b", text)) >= 3
                    and re.search(r"(?im)^\s*сумма расч[её]та\b", text)):
                yield ([n], "В расчёте цены видны признаки таблицы. Проверьте разметку страницы.", r"таблиц")


def build_analysis(source_id: int, answer: dict, pages: list[dict]) -> dict:
    """Add deterministic fields to the validated reply before writing ocr_results.analysis."""
    validate_analysis(answer, pages)
    if type(source_id) is not int or not 0 < source_id < 2**63:
        raise ContractError("invalid_source_id")
    documents = []
    review_items = list(answer["review_items"])
    for doc in answer["documents"]:
        kind = doc["type"]
        for numbers, reason, pattern in _review_flags(doc, pages):
            if not any(any(n in numbers for n in item["pages"]) and re.search(pattern, item["reason"], re.I)
                       for item in answer["review_items"]):
                review_items.append({"pages": list(numbers), "reason": reason})
        category = CATEGORY_BY_TYPE.get(kind, kind)  # other → other, None → None
        fallback = CATEGORIES[category]["types"][kind] if category in CATEGORIES else "Документ"
        title = " ".join((doc["title"] or fallback).split())
        party = " ".join(doc["counterparty"].split()) if doc["counterparty"] else None
        documents.append({
            **doc,
            "category": category,
            "title": title,
            "counterparty": party,
            "filename": pdf_filename(
                source_id, doc["from"], doc["to"], title, doc["document_date"], counterparty=party,
            ),
        })
    return {"documents": documents, "review_items": review_items}
