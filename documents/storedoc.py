"""StoreDoc transactions for one generation of a source's documents."""

from datetime import datetime, timezone

from pymongo import ReturnDocument
from pymongo.errors import BulkWriteError, DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from .build_plan import retained_ids


class PublicationError(ValueError):
    """Fixed diagnostic codes only. Do not log driver errors or documents."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def require(ok, code):
    if not ok:
        raise PublicationError(code)


_INDEXES = (
    ("documents", [("source_id", 1), ("status", 1), ("source_pages.from", 1)], {}),
    ("document_revisions", [("document_id", 1), ("revision", 1)], {"unique": True}),
    ("document_builds", [("source_id", 1), ("generation", -1)],
     {"unique": True, "partialFilterExpression": {"state": "published"}}),
)


def _has_index(collection, keys, options):
    return any(list(index["key"]) == keys
               and not index.get("sparse")
               and bool(index.get("unique")) == bool(options.get("unique"))
               and index.get("partialFilterExpression") == options.get("partialFilterExpression")
               for index in collection.index_information().values())


def check_schema(db):
    for name, keys, options in _INDEXES:
        require(_has_index(db[name], keys, options), "schema_not_ready")
    high = db.documents.find_one({}, {"_id": 1}, sort=[("_id", -1)])
    counter = db.counters.find_one({"_id": "documents"})
    seq = (counter or {}).get("sequence")
    require(isinstance(seq, int) and not isinstance(seq, bool) and 0 <= seq < 2**63
            and (not high or seq >= high["_id"]), "invalid_counter")


def install_schema(db):
    """One explicit admin operation. Never repair legacy collections implicitly."""
    names = set(db.list_collection_names())
    require({"sources", "receipts", "ocr_results", "counters"} <= names, "missing_input_schema")
    if any(name in names and db[name].find_one({}, {"_id": 1}) for name, _, _ in _INDEXES):
        check_schema(db)
        return
    for name, keys, options in _INDEXES:
        if not _has_index(db[name], keys, options):
            db[name].create_index(keys, **options)
    db.counters.update_one({"_id": "documents"}, {"$setOnInsert": {"sequence": 0}}, upsert=True)
    check_schema(db)


def transaction(db, callback):
    # The driver may invoke callback repeatedly. No object I/O inside callbacks.
    with db.client.start_session() as session:
        return session.with_transaction(callback, read_concern=ReadConcern("snapshot"),
                                        write_concern=WriteConcern("majority"))


def latest(db, sid, session):
    return db.document_builds.find_one(
        {"source_id": sid, "state": "published"}, {"generation": 1, "members": 1},
        sort=[("generation", -1)], session=session,
    ) or {"generation": 0, "members": []}


def _member(card):
    return {"document_id": card["_id"], "revision": card["revision"]}


def _current(db, sid, session, generation):
    current = latest(db, sid, session)
    require(current["generation"] == generation, "generation_changed")
    cards = list(db.documents.find(
        {"source_id": sid, "status": "published"}, session=session
    ).sort("source_pages.from", 1))
    require([_member(c) for c in cards] == current["members"], "card_set_changed")
    return {c["_id"]: c for c in cards}


def _reserve_ids(db, session, count):
    if not count:
        return iter(())
    counter = db.counters.find_one_and_update(
        {"_id": "documents"}, {"$inc": {"sequence": count}},
        return_document=ReturnDocument.AFTER, session=session,
    )
    require(counter and count <= counter["sequence"] < 2**63, "invalid_counter")
    high = counter["sequence"]
    return iter(range(high - count + 1, high + 1))


def reserve(db, request, predecessors):
    """Pin the complete identity map and allocate all new IDs exactly once."""
    def prepare(session):
        previous = db.document_builds.find_one({"_id": request["_id"]}, session=session)
        if previous:
            return previous
        old = _current(db, request["source_id"], session, request["base_generation"])
        retained = retained_ids(list(old), predecessors)
        ids = _reserve_ids(db, session, retained.count(None))
        slots = []
        for keep, parents in zip(retained, predecessors, strict=True):
            slots.append({"document_id": keep if keep else next(ids),
                          "revision": old[keep]["revision"] + 1 if keep else 1,
                          "parents": [_member(old[p]) for p in parents]})
        retired = [_member(c) for key, c in old.items() if key not in retained]
        build = {**request, "slots": slots, "retire": retired,
                 "created_at": datetime.now(timezone.utc), "state": "prepared"}
        db.document_builds.insert_one(build, session=session)
        return build

    try:
        return transaction(db, prepare)
    except PyMongoError:
        # A concurrent retry or a lost commit reply can leave a valid reservation.
        saved = db.document_builds.find_one({"_id": request["_id"]})
        if saved is None:
            raise
        return saved


def review(db, build, code):
    db.document_builds.update_one(
        {"_id": build["_id"], "state": "prepared", "request_sha256": build["request_sha256"]},
        {"$set": {"state": "needs_review", "review_code": code}},
    )
    result = db.document_builds.find_one({"_id": build["_id"]})
    require(result and result["state"] in ("needs_review", "published"), "unconfirmed_review")
    return result


def _write_set(db, session, build, drafts, old, now):
    new, revisions = [], []

    def record(card, parents):
        key = card["_id"]
        if key in old:
            prior = old[key]
            require(card["revision"] == prior["revision"] + 1, "revision_changed")
            result = db.documents.replace_one(
                {"_id": key, "source_id": build["source_id"], "revision": prior["revision"],
                 "status": "published", "build_id": prior["build_id"]}, card, session=session)
            require(result.matched_count == 1, "revision_changed")
        else:
            require(card["revision"] == 1, "missing_predecessor")
            new.append(card)
        revisions.append({**_member(card), "card": card, "parents": parents,
                          "actor_id": build["actor_id"], "reason": build["reason"],
                          "recorded_at": now})

    common = {"updated_at": now, "build_id": build["_id"]}
    for slot, draft in zip(build["slots"], drafts, strict=True):
        key = slot["document_id"]
        record({**draft, **common, "_id": key, "revision": slot["revision"],
                "created_at": old[key]["created_at"] if key in old else now,
                "status": "published"}, slot["parents"])
    for parent in build["retire"]:
        prior = old[parent["document_id"]]
        record({**prior, **common, "revision": parent["revision"] + 1, "status": "retired"},
               [parent])
    if new:
        db.documents.insert_many(new, session=session)
    db.document_revisions.insert_many(revisions, session=session)


def commit(db, build, snapshot, drafts, revalidate):
    """Commit cards, history, retirements and generation together."""
    def write(session):
        saved = db.document_builds.find_one({"_id": build["_id"]}, session=session)
        require(saved and saved["request_sha256"] == build["request_sha256"], "build_conflict")
        if saved["state"] == "published":
            return
        require(saved["state"] == "prepared" and saved["slots"] == build["slots"]
                and saved["retire"] == build["retire"]
                and saved["analysis_revision_id"] == build["analysis_revision_id"], "build_conflict")
        old = _current(db, build["source_id"], session, build["base_generation"])
        require({p["document_id"]: p["revision"] for slot in build["slots"] for p in slot["parents"]}
                == {key: c["revision"] for key, c in old.items()}, "revision_changed")
        revalidate(session)
        now = datetime.now(timezone.utc)
        _write_set(db, session, build, drafts, old, now)
        fields = {"state": "published", "published_at": now, "snapshot": snapshot,
                  "generation": build["base_generation"] + 1,
                  "members": [{"document_id": s["document_id"], "revision": s["revision"]}
                              for s in build["slots"]]}
        result = db.document_builds.update_one(
            {"_id": build["_id"], "state": "prepared"}, {"$set": fields}, session=session)
        require(result.matched_count == 1, "build_conflict")

    try:
        transaction(db, write)
    except PyMongoError as exc:
        saved = db.document_builds.find_one({"_id": build["_id"]})
        if saved and saved["state"] == "published":
            return
        errors = exc.details.get("writeErrors", []) if isinstance(exc, BulkWriteError) else []
        if isinstance(exc, DuplicateKeyError) or any(e.get("code") == 11000 for e in errors):
            raise PublicationError("publication_conflict") from None
        raise


def read_publication(db, build_id, request_sha256):
    """Read the exact historical generation, even if a later build already won."""
    def read(session):
        build = db.document_builds.find_one({"_id": build_id}, session=session)
        require(build and build["state"] == "published"
                and build["request_sha256"] == request_sha256, "unconfirmed_build")
        sid = build["source_id"]
        current = latest(db, sid, session)
        require(current["generation"] >= build["generation"], "unconfirmed_generation")
        pairs = build["members"] + [{"document_id": p["document_id"], "revision": p["revision"] + 1}
                                    for p in build["retire"]]
        ids = [p["document_id"] for p in pairs]
        revisions = db.document_revisions.find(
            {"document_id": {"$in": ids}, "card.build_id": build_id}, session=session)
        cards = {r["document_id"]: r["card"] for r in revisions
                 if r["revision"] == r["card"]["revision"]}
        require(len(cards) == len(pairs) and all(
            p["document_id"] in cards and _member(cards[p["document_id"]]) == p for p in pairs
        ), "unconfirmed_history")
        for key, card in cards.items():
            status = "retired" if key in {p["document_id"] for p in build["retire"]} else "published"
            require(card["status"] == status and card["source_id"] == sid, "unconfirmed_card")
        if current["generation"] == build["generation"]:
            live = db.documents.find({"_id": {"$in": ids}}, session=session)
            require(current["_id"] == build_id and current["members"] == build["members"]
                    and {c["_id"]: c for c in live} == cards, "unconfirmed_card")
        return build, [cards[p["document_id"]] for p in build["members"]]

    return transaction(db, read)
