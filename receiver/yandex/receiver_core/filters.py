"""Фильтры писем по заголовкам и проверка размеров изображений."""

import re
from email.utils import getaddresses
from io import BytesIO


IMAGE_MIN_SIDE = 200
STOP_WORD_HEADERS = ("Subject", "From", "To", "Cc", "Reply-To", "Bcc")


def stop_word_field(message_headers, stop_words):
    for field in STOP_WORD_HEADERS:
        headers = message_headers.get_all(field, [])
        if not headers:
            continue
        addresses = (
            {address.casefold() for _, address in getaddresses(headers)}
            if field != "Subject" else set()
        )
        for word in stop_words:
            if re.fullmatch(r"@[^@\s]+", word):
                if field == "From" and any(address.endswith(word) for address in addresses):
                    return field
                continue
            if re.fullmatch(r"[^@\s]+@[^@\s]+", word):
                if word in addresses:
                    return field
                continue
            pattern = rf"(?<!\w){re.escape(word)}(?!\w)"
            if any(re.search(pattern, " ".join(str(header).casefold().split())) for header in headers):
                return field
    return None


def image_dimensions(data):
    from PIL import Image

    try:
        with Image.open(BytesIO(data)) as image:
            return image.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
