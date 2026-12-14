"""Обработка писем и вложений с учётом фильтров и повторных запусков."""

from itertools import islice

from .diagnostics import ReceiverError, error_summary, report
from .filters import IMAGE_MIN_SIDE, image_dimensions, stop_word_field
from .gmail import gmail_headers, mime_parts
from .object_storage import storage_key


def run(gmail, *, account, query, limit, storage=None, database=None, max_pages=10, stop_words=()):
    if gmail.account().casefold() != account:
        raise ReceiverError("connected Gmail account does not match the configured account")
    if (storage is None) != (database is None):
        raise ReceiverError("StoreDoc and Object Storage must be configured together")
    summary = {
        "messages_matched": 0, "messages_skipped": 0, "messages_failed": 0,
        "messages_filtered": 0, "files_read": 0, "files_failed": 0, "files_filtered": 0,
        "storage_enabled": storage is not None,
        "files_verified": 0, "storage_failures": 0, "storedoc_enabled": database is not None,
        "receipts_written": 0, "sources_written": 0, "database_failures": 0,
        "scan_truncated": False,
    }
    remaining = limit
    pages = gmail.message_pages(query, 100 if database is not None else min(limit, 100))
    for ids, has_more in islice(pages, max_pages):
        summary["scan_truncated"] = has_more
        try:
            processed = database.processed(ids) if database is not None and ids else set()
        except Exception as error:
            summary["database_failures"] += 1
            report("storedoc_lookup_failed", **error_summary(error))
            break
        for message_id in ids:
            summary["messages_matched"] += 1
            if message_id in processed:
                summary["messages_skipped"] += 1
                continue
            remaining -= 1
            receive_message(gmail, message_id, storage, database, summary, stop_words)
            if remaining == 0:
                break
        if remaining == 0:
            break
    summary["scan_truncated"] = (
        remaining > 0 and not summary["database_failures"] and summary["scan_truncated"]
    )
    summary["status"] = "failed" if any(summary[name] for name in (
        "messages_failed", "files_failed", "storage_failures", "database_failures"
    )) else "ok"
    report("receiver_complete", **summary)
    return summary


def receive_message(gmail, message_id, storage, database, summary, stop_words):
    try:
        message = gmail.message(message_id)
        parts = [part for part in mime_parts(message["payload"]) if part.get("filename")]
        headers = gmail_headers(message["payload"]) if stop_words else None
        filtered_field = stop_word_field(headers, stop_words) if stop_words else None
        raw = receipt = None
        if database is not None:
            if filtered_field:
                body = gmail.filtered_body(message_id, message["payload"])
                receipt = gmail.receipt(message_id, message, headers, body)
            else:
                raw = gmail.raw(message_id)
                part = raw.get_body(preferencelist=("plain", "html"))
                body = part.get_content() if part is not None else ""
                receipt = gmail.receipt(message_id, message, raw, body)
    except Exception as error:
        summary["messages_failed"] += 1
        report("gmail_message_failed", message_id=message_id, **error_summary(error))
        return
    report("gmail_message_read", message_id=message_id, attachment_count=len(parts))
    if filtered_field:
        summary["messages_filtered"] += 1
        report("gmail_message_filtered", message_id=message_id, field=filtered_field)
        files, failed = [], False
    else:
        files, failed = read_files(gmail, message_id, parts, raw, storage, database, summary)
    if files is None:
        summary["messages_skipped"] += 1
        return
    if database is None or failed:
        return
    try:
        registered = database.register(receipt, files)
    except Exception as error:
        summary["database_failures"] += 1
        report("storedoc_register_failed", message_id=message_id, **error_summary(error))
        return
    if registered:
        summary["receipts_written"] += 1
        summary["sources_written"] += len(files)
        report("storedoc_receipt_registered", message_id=message_id, sources=len(files))
    else:
        summary["messages_skipped"] += 1


def read_files(gmail, message_id, parts, raw, storage, database, summary):
    files = []
    failed = False
    for index, part in enumerate(parts, start=1):
        try:
            attachment = gmail.download_attachment(message_id, part, raw)
        except Exception as error:
            failed = True
            summary["files_failed"] += 1
            report("gmail_attachment_failed", message_id=message_id, filename=part["filename"],
                   **error_summary(error))
            continue
        summary["files_read"] += 1
        if attachment.mime_type.casefold().startswith("image/"):
            size_px = image_dimensions(attachment.data)
            if size_px is None:
                report("gmail_image_dimensions_unknown", message_id=message_id, filename=attachment.name)
            elif min(size_px) < IMAGE_MIN_SIDE:
                summary["files_filtered"] += 1
                report("gmail_small_image_skipped", message_id=message_id, filename=attachment.name,
                       width=size_px[0], height=size_px[1])
                continue
        source_sha256 = attachment.sha256
        size = len(attachment.data)
        report("gmail_attachment_read", message_id=message_id, filename=attachment.name,
               mime_type=attachment.mime_type, size_bytes=size, sha256=source_sha256)
        if storage is None:
            continue
        try:
            source_id = database.reserve_source(message_id, index)
        except Exception as error:
            summary["database_failures"] += 1
            report("storedoc_reservation_failed", message_id=message_id, filename=attachment.name,
                   **error_summary(error))
            return [], True
        if source_id is None:
            return None, False
        key = storage_key(source_id, attachment.name)
        try:
            verified = storage.store_and_verify(key, attachment, source_sha256)
        except Exception as error:
            failed = True
            summary["storage_failures"] += 1
            report("storage_attachment_failed", message_id=message_id, object_key=key,
                   filename=attachment.name, **error_summary(error))
            continue
        summary["files_verified"] += 1
        report("storage_attachment_verified", message_id=message_id, bucket=storage.bucket,
               object_key=key, size_bytes=size, sha256_source=source_sha256, **verified)
        file = {
            "filename": attachment.name, "mime_type": attachment.mime_type, "size_bytes": size,
            "sha256": source_sha256, "bucket": storage.bucket, "object_key": key,
        }
        if verified["version_id"] and verified["version_id"] != "null":
            file["version_id"] = verified["version_id"]
        files.append((source_id, file))
    return files, failed
