"""Publish one complete source. Permissions and credentials belong to the caller."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re

from bson.int64 import Int64
from pypdf import PdfReader

from analyzer.analyzer_core.contract import extract_pages

from . import storedoc
from .build_plan import pdf_key, prepare, render_drafts
from .storedoc import PublicationError, require


BUILDER_VERSION = "1"
PDF = "application/pdf"
JSON = "application/json"


def _numbers(value):
    # StoreDoc may return NumberLong for otherwise ordinary positive IDs and sizes.
    if isinstance(value, Int64):
        return int(value)
    if isinstance(value, dict):
        return {k: _numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    return value


def _inputs(db, sid, session):
    source = db.sources.find_one({"_id": sid}, {"receipt_id": 1, "file": 1}, session=session)
    source = _numbers(source)
    require(source and type(source.get("receipt_id")) is int and isinstance(source.get("file"), dict),
            "missing_source")
    receipt = db.receipts.find_one({"_id": source["receipt_id"]}, {"_id": 1}, session=session)
    require(receipt, "missing_receipt")
    ocr = db.ocr_results.find_one({"_id": sid}, {
        "source_sha256": 1, "page_count": 1, "model": 1, "status": 1,
        "recognized_at": 1, "pages": 1, "analysis": 1,
    }, session=session)
    require(ocr, "missing_ocr")
    for field in ("_id", "page_count", "analysis"):
        if field in ocr:
            ocr[field] = _numbers(ocr[field])
    return source, _numbers(receipt), ocr


def _load(db, store, sid, corrected):
    require(type(sid) is int and 0 < sid < 2**63, "invalid_source_id")
    inputs = storedoc.transaction(db, lambda session: _inputs(db, sid, session))
    require(inputs[0]["file"].get("mime_type") == PDF, "unsupported_source_format")
    original = store.original(inputs[0]["file"])
    plan = prepare(*inputs, original, corrected=corrected)
    return plan, original


def preview(db, store, *, source_id, corrected=None):
    """Fingerprint a proposed input without reserving IDs or uploading objects."""
    plan, _ = _load(db, store, source_id, corrected)
    latest = storedoc.transaction(db, lambda session: storedoc.latest(db, source_id, session))
    docs = plan.documents()
    return {"source_id": source_id, "analysis_revision_id": plan.analysis_revision_id,
            "document_count": len(docs), "page_count": docs[-1]["to"],
            "base_generation": latest["generation"], "members": latest["members"]}


def _verify_pdf(data, card):
    doc = PdfReader(BytesIO(data), strict=True)
    require(len(doc.pages) == card["file"]["page_count"], "pdf_page_mismatch")
    for page, expected in zip(doc.pages, card["text"].split("\f"), strict=True):
        require("".join(page.extract_text().split()) == "".join(expected.split()), "pdf_text_mismatch")


def _font_hash(font_path):
    return sha256(Path(font_path).read_bytes()).hexdigest()


def _upload(store, plan, original, font_path, build):
    snapshot = store.put_verified(plan.snapshot_key, plan.snapshot, JSON)
    results = render_drafts(plan, original, font_path,
                            expected_revision_id=build["analysis_revision_id"])
    cards = []
    for slot, (draft, data) in zip(build["slots"], results, strict=True):
        file = draft["file"]
        key = pdf_key(slot["document_id"], slot["revision"], file["sha256"])
        _verify_pdf(data, draft)
        # put_verified reads the actual version back and verifies the same bytes.
        ref = store.put_verified(key, data, PDF)
        require(ref["sha256"] == file["sha256"] and ref["size_bytes"] == file["size_bytes"],
                "pdf_hash_mismatch")
        cards.append({**draft, "file": {**file, **ref}})
    require(cards and _font_hash(font_path) == build["font_sha256"], "font_changed")
    return snapshot, cards


def _verified_result(db, store, build_id, digest):
    build, cards = storedoc.read_publication(db, build_id, digest)
    snapshot = build["snapshot"]
    sid = build["source_id"]
    revision = build["analysis_revision_id"]
    require(snapshot["sha256"] == revision and snapshot["mime_type"] == JSON
            and snapshot["object_key"] == f"sources/{sid}/snapshots/{revision}.json",
            "snapshot_mismatch")
    payload = json.loads(store.read_verified(snapshot))
    require(payload["source_id"] == sid and payload["source_file"]["sha256"] == build["source_sha256"]
            and len(payload["effective_documents"]) == len(cards), "snapshot_mismatch")
    pages = extract_pages(payload["ocr"]["pages"])
    for card, item in zip(cards, payload["effective_documents"], strict=True):
        file = card["file"]
        require(card["analysis_revision_id"] == revision and card["source_sha256"] == build["source_sha256"]
                and all(k in card and card[k] == v for k, v in item.items() if k not in ("from", "to"))
                and card["text"] == "\f".join(p["text"] for p in pages[item["from"] - 1:item["to"]])
                and card["source_pages"] == {"from": item["from"], "to": item["to"]}
                and file["page_count"] == item["to"] - item["from"] + 1
                and file["object_key"] == pdf_key(card["_id"], card["revision"], file["sha256"]),
                "unconfirmed_file")
        _verify_pdf(store.read_verified(file), card)
    return {"build_id": build_id, "source_id": sid, "generation": build["generation"],
            "members": build["members"], "state": "published"}


def _request_hash(**options):
    payload = json.dumps(options, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode("utf-8")).hexdigest()


def _check_request(previous, digest):
    require(previous["request_sha256"] == digest, "build_id_reused")
    require(previous["state"] in ("prepared", "published"), "needs_review")


def publish(db, store, font_path, *, source_id, build_id, actor_id, reason, base_generation=0,
            predecessors=None, corrected=None, expected_analysis_revision_id=None):
    """Retry with the same operation ID. An operator must approve later generations."""
    require(isinstance(build_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.-]{0,127}", build_id),
            "invalid_build_id")
    require(type(source_id) is int and 0 < source_id < 2**63, "invalid_source_id")
    require(all(isinstance(x, str) and x.strip() and len(x) <= 1024 for x in (actor_id, reason)),
            "invalid_audit_fields")
    require(type(base_generation) is int and 0 <= base_generation < 2**63 - 1, "invalid_generation")
    require(not base_generation or predecessors is not None, "missing_identity_map")
    require(not base_generation and corrected is None or expected_analysis_revision_id is not None,
            "approval_digest_required")
    digest = _request_hash(source_id=source_id, base_generation=base_generation, actor_id=actor_id,
                           reason=reason, corrected=corrected, predecessors=predecessors,
                           expected_analysis_revision_id=expected_analysis_revision_id,
                           output_bucket=store.output_bucket)
    storedoc.check_schema(db)
    saved = db.document_builds.find_one({"_id": build_id})
    if saved:
        _check_request(saved, digest)
        if saved["state"] == "published":
            return _verified_result(db, store, build_id, digest)

    try:
        plan, original = _load(db, store, source_id, corrected)
        require(not saved or saved["analysis_revision_id"] == plan.analysis_revision_id, "input_changed")
    except ValueError:
        if not saved:
            raise
        if storedoc.review(db, saved, "input_changed")["state"] == "published":
            return _verified_result(db, store, build_id, digest)
        raise PublicationError("input_changed") from None
    require(expected_analysis_revision_id is None or expected_analysis_revision_id == plan.analysis_revision_id,
            "approval_digest_mismatch")
    count = len(plan.documents())
    if predecessors is None:
        predecessors = [[] for _ in range(count)]
    require(isinstance(predecessors, list) and len(predecessors) == count, "invalid_identity_map")
    request = {
        "_id": build_id, "source_id": source_id, "base_generation": base_generation,
        "request_sha256": digest, "analysis_revision_id": plan.analysis_revision_id,
        "source_sha256": plan.source_sha256, "builder_version": BUILDER_VERSION,
        "font_sha256": _font_hash(font_path), "actor_id": actor_id, "reason": reason,
        "snapshot": {"bucket": store.output_bucket, "object_key": plan.snapshot_key,
                     "mime_type": JSON, "size_bytes": len(plan.snapshot),
                     "sha256": plan.analysis_revision_id},
    }
    build = saved or storedoc.reserve(db, request, predecessors)
    _check_request(build, digest)
    if build["state"] == "published":
        return _verified_result(db, store, build_id, digest)
    require(all(build[k] == v for k, v in request.items()), "reservation_mismatch")

    def revalidate(session):
        inputs = _inputs(db, source_id, session)
        latest = prepare(*inputs, original, corrected=corrected)
        require(latest.analysis_revision_id == plan.analysis_revision_id, "input_changed")

    try:
        snapshot, drafts = _upload(store, plan, original, font_path, build)
        storedoc.commit(db, build, snapshot, drafts, revalidate)
    except ValueError as exc:
        # Only deterministic validation errors block this build. A network failure
        # leaves the reservation intact. Never persist free-form exception text.
        code = exc.code if isinstance(exc, PublicationError) else "validation_failed"
        result = storedoc.review(db, build, code)
        if result["state"] != "published":
            raise PublicationError(code) from None
    return _verified_result(db, store, build_id, digest)
