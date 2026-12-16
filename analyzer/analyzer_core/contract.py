"""Input text and output contract for one document analysis request."""

import json
import re
from pathlib import Path

from .filenames import pdf_filename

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
ANALYSIS_SCHEMA = _object(documents={"type": "array", "items": _DOCUMENT})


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


def _scalar(value):
    """Keep nested model keys and values unsupported by BSON out of indexed fields."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return value
    if isinstance(value, float) or (type(value) is int and -(2**63) <= value < 2**63):
        return value
    return None


def _document(source_id, item, page_count):
    # Derive only known fields. The original, including malformed fields, stays in raw_response.
    doc = {key: _scalar(item.get(key)) for key in _DOCUMENT["properties"]}
    tables = item.get("table_pages")
    if isinstance(tables, list):
        doc["table_pages"] = [_scalar(value) for value in tables]
    kind = doc["type"]
    category = CATEGORY_BY_TYPE.get(kind, "other" if kind == "other" else None)
    fallback = CATEGORIES[category]["types"][kind] if category in CATEGORIES else "Документ"
    title = doc["title"] if isinstance(doc["title"], str) else ""
    party = doc["counterparty"] if isinstance(doc["counterparty"], str) else ""
    title = " ".join(title.split()) or fallback
    party = " ".join(party.split()) or None
    # Keep model fields intact, but never copy names or ID numbers from them into personal filenames.
    file_title, file_party = (fallback, None) if category == "personal_documents" else (title, party)
    filename = None
    try:
        if type(doc["to"]) is int and doc["to"] <= page_count:
            filename = pdf_filename(source_id, doc["from"], doc["to"], file_title,
                                    doc["document_date"], counterparty=file_party)
    except ValueError:
        # A bad date or page range only prevents deriving a filename.
        pass
    return {**doc, "category": category, "title": title, "counterparty": party, "filename": filename}


def decode_answer(raw: str) -> dict | None:
    """Accept an entire JSON object, optionally wrapped in one Markdown fence."""
    text = raw.strip().removeprefix("\ufeff").strip()
    block = re.fullmatch(r"(```|~~~)(?:[ \t]*json)?\s*(\{.*\})\s*\1", text, re.IGNORECASE | re.DOTALL)
    try:
        answer = json.loads(block[2] if block else text)
    except (ValueError, RecursionError):
        return None
    return answer if isinstance(answer, dict) else None


def build_analysis(source_id: int, answer, pages: list[dict]) -> dict:
    """Derive documents without rejecting or correcting the model's page assignments."""
    if type(source_id) is not int or not 0 < source_id < 2**63:
        raise ContractError("invalid_source_id")
    items = answer.get("documents") if isinstance(answer, dict) else None
    if not isinstance(items, list):
        return {"documents": []}
    return {"documents": [_document(source_id, item, len(pages))
                          for item in items if isinstance(item, dict)]}
