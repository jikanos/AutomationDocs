"""Validate one source and freeze the inputs to a document build, without I/O."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from analyzer.analyzer_core.ai_studio import result_status
from analyzer.analyzer_core.contract import (
    CONTENT_TYPES, DOCUMENT_TYPES, build_analysis, extract_pages,
)
from analyzer.analyzer_core.filenames import valid_date


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _string(value):
    return isinstance(value, str) and bool(value.strip())


def pdf_key(document_id, revision, digest):
    """The digest is the SHA-256 of the generated PDF bytes."""
    if not (_positive(document_id) and _positive(revision)
            and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("invalid_pdf_identity")
    return f"documents/{document_id}/revisions/{revision}/{digest}/searchable.pdf"


def retained_ids(previous_ids, predecessors):
    """Return one retained ID or None (reserve a new ID) per proposed document.

    The caller must pass the complete current set for this source and explicit
    operator-approved mappings. Never infer identity from ranges or list order.
    """
    if (not isinstance(previous_ids, (list, tuple)) or not isinstance(predecessors, (list, tuple))
            or not predecessors or any(not _positive(i) for i in previous_ids)):
        raise ValueError("invalid_identity_map")
    previous = set(previous_ids)
    if len(previous) != len(previous_ids):
        raise ValueError("duplicate_previous_id")
    counts = Counter()
    for parents in predecessors:
        if not isinstance(parents, (tuple, list)) or any(not _positive(i) for i in parents):
            raise ValueError("invalid_parents")
        if len(set(parents)) != len(parents) or (previous and not parents):
            raise ValueError("incomplete_or_duplicate_parents")
        counts.update(parents)
    if set(counts) != previous:
        raise ValueError("missing_or_foreign_parent")
    if any(len(group) > 1 and any(counts[i] > 1 for i in group) for group in predecessors):
        raise ValueError("ambiguous_split_and_merge")
    return [p[0] if len(p) == 1 and counts[p[0]] == 1 else None for p in predecessors]


@dataclass(frozen=True)
class BuildPlan:
    source_id: int
    source_sha256: str
    snapshot: bytes = field(repr=False)

    @property
    def analysis_revision_id(self):
        return sha256(self.snapshot).hexdigest()

    @property
    def snapshot_key(self):
        return f"sources/{self.source_id}/snapshots/{self.analysis_revision_id}.json"

    def documents(self):
        # Each read returns fresh values. Callers cannot mutate the frozen input.
        return json.loads(self.snapshot)["effective_documents"]


def _validate_ranges(items, count):
    if not isinstance(items, list) or not items:
        raise ValueError("empty_document_set")
    expected = 1
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid_document")
        start, end = item.get("from"), item.get("to")
        if not (_positive(start) and _positive(end) and start == expected and start <= end <= count):
            raise ValueError("invalid_page_coverage")
        expected = end + 1
    if expected != count + 1:
        raise ValueError("incomplete_page_coverage")


def _valid_tables(item):
    pages = item.get("table_pages")
    if not isinstance(pages, list):
        return False
    if item["content_type"] == "text":
        return not pages
    return (bool(pages)
            and all(type(p) is int and item["from"] <= p <= item["to"] for p in pages)
            and sorted(set(pages)) == pages)


def _effective_documents(sid, items, pages):
    _validate_ranges(items, len(pages))
    for item in items:
        if item.get("type") not in (*DOCUMENT_TYPES, None) or item.get("content_type") not in CONTENT_TYPES:
            raise ValueError("invalid_classification")
        if not valid_date(item.get("document_date")):
            raise ValueError("invalid_document_date")
        for key in ("title", "counterparty", "number"):
            if item.get(key) is not None and not _string(item[key]):
                raise ValueError("invalid_metadata")
    # Recompute the category and safe export name after any boundary correction.
    docs = build_analysis(sid, {"documents": items}, pages)["documents"]
    for doc, item in zip(docs, items, strict=True):
        doc["number"] = item.get("number")
        doc["table_review"] = not _valid_tables(item)
        if doc["table_review"]:
            doc["table_pages"] = []
    return docs


def prepare(source, receipt, ocr, original, *, corrected=None):
    """Return a deterministic private snapshot. No upload or ID allocation."""
    if not isinstance(source, dict) or not isinstance(ocr, dict) or not isinstance(original, bytes):
        raise ValueError("invalid_input")
    sid = source.get("_id")
    rid = source.get("receipt_id")
    if not (_positive(sid) and _positive(rid) and isinstance(receipt, dict)
            and _positive(receipt.get("_id")) and receipt["_id"] == rid):
        raise ValueError("invalid_source_or_receipt")
    f = source.get("file")
    if not isinstance(f, dict) or not all(_string(f.get(k)) for k in ("bucket", "object_key")):
        raise ValueError("missing_object_reference")
    if f.get("version_id") is not None and not _string(f["version_id"]):
        raise ValueError("invalid_object_version")
    if not _positive(f.get("size_bytes")) or len(original) != f["size_bytes"]:
        raise ValueError("source_size_mismatch")
    digest = sha256(original).hexdigest()
    if digest != f.get("sha256") or digest != ocr.get("source_sha256"):
        raise ValueError("source_hash_mismatch")
    pages, count = ocr.get("pages"), ocr.get("page_count")
    recognized = ocr.get("recognized_at")
    if not (_positive(ocr.get("_id")) and ocr["_id"] == sid and "status" not in ocr
            and ocr.get("model") == "page" and _positive(count)
            and isinstance(pages, list) and len(pages) == count and isinstance(recognized, datetime)):
        raise ValueError("ocr_not_ready")
    analysis = ocr.get("analysis")
    if result_status(analysis) != "completed" or analysis.get("status") not in (None, "completed"):
        raise ValueError("analysis_not_ready")
    # StoreDoc readers may return naive UTC datetimes.
    if recognized.tzinfo is None:
        recognized = recognized.replace(tzinfo=timezone.utc)
    items = analysis["documents"] if corrected is None else corrected
    documents = _effective_documents(sid, items, extract_pages(pages))
    snapshot = {
        "schema_version": 1, "source_id": sid, "receipt_id": rid,
        "source_file": {k: f[k] for k in ("bucket", "object_key", "version_id",
                                           "sha256", "size_bytes", "mime_type") if k in f},
        "ocr": {"model": ocr["model"], "recognized_at": recognized.astimezone(timezone.utc).isoformat(),
                "page_count": count, "pages": pages},
        "analysis": {k: analysis[k] for k in ("model", "status", "completion_status",
                                              "raw_response", "documents") if k in analysis},
        "correction": corrected, "effective_documents": documents,
    }
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return BuildPlan(sid, digest, payload)


def render_drafts(plan, original, font_path, *, expected_revision_id=None):
    """Yield private (partial card, PDF bytes) pairs. Publish only after the entire set passes."""
    from .pdf_pilot import build_pdf

    if sha256(original).hexdigest() != plan.source_sha256:
        raise ValueError("source_hash_mismatch")
    revision_id = plan.analysis_revision_id
    if expected_revision_id is not None and revision_id != expected_revision_id:
        raise ValueError("unexpected_snapshot_digest")
    snapshot = json.loads(plan.snapshot)
    if (snapshot["source_id"] != plan.source_id
            or snapshot["source_file"]["sha256"] != plan.source_sha256):
        raise ValueError("snapshot_mismatch")
    if snapshot["source_file"].get("mime_type") != "application/pdf":
        raise ValueError("unsupported_source_format")
    pages = snapshot["ocr"]["pages"]
    if snapshot.get("schema_version") != 1 or snapshot["ocr"]["page_count"] != len(pages):
        raise ValueError("invalid_snapshot")
    _validate_ranges(snapshot["effective_documents"], len(pages))
    text = extract_pages(pages)
    for doc in snapshot["effective_documents"]:
        start, end = doc.pop("from"), doc.pop("to")
        pdf = build_pdf(original, pages, start, end, font_path)
        yield {
            **doc, "source_id": plan.source_id, "source_sha256": plan.source_sha256,
            "source_pages": {"from": start, "to": end},
            "analysis_revision_id": revision_id,
            "text": "\f".join(page["text"] for page in text[start - 1:end]),
            "file": {"sha256": sha256(pdf).hexdigest(), "size_bytes": len(pdf),
                     "mime_type": "application/pdf", "page_count": end - start + 1},
        }, pdf
