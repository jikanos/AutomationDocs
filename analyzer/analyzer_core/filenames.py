"""Create user-facing PDF names. This module never opens or moves files."""

import re
import unicodedata
from datetime import date

MAX_NAME_BYTES = 220


def valid_date(value):
    if value is None:
        return True
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _clean_part(value):
    text = unicodedata.normalize("NFC", value or "")
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    text = re.sub(r'[<>:/\\|?*]+', "-", text.replace('"', ''))
    text = " ".join(text.split()).strip(" .-")
    return re.sub(r"(?i)(?:\.pdf)+$", "", text).rstrip(" .-")


def _truncate(text, budget):
    return text.encode("utf-8")[:budget].decode("utf-8", "ignore").rstrip(" .-")


def pdf_filename(source_id, first, last, title, document_date, counterparty=None):
    """Keep the original page range and date intact even for very long names."""
    if not all(type(n) is int and 0 < n < 2**63 for n in (source_id, first, last)) or last < first:
        raise ValueError("invalid_document_id_or_range")
    if not valid_date(document_date):
        raise ValueError("invalid_document_date")
    pages = str(first) if first == last else f"{first}-{last}"
    suffix = f" — S{source_id}-P{pages} — {document_date or 'Без даты'}.pdf"
    budget = MAX_NAME_BYTES - len(suffix.encode("utf-8"))
    label = _clean_part(title) or "Документ"
    party = _clean_part(counterparty)
    if not party:
        return _truncate(label, budget) + suffix
    separator = " — "
    budget -= len(separator.encode("utf-8"))
    # Split the available space when both parts are long. A short title frees space for the name.
    party_limit = budget - min(len(label.encode("utf-8")), budget // 2)
    party = _truncate(party, party_limit)
    label = _truncate(label, budget - len(party.encode("utf-8")))
    return label + separator + party + suffix
