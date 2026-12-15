"""Подключение к StoreDoc и транзакционная запись поступлений."""

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from .diagnostics import ReceiverError
from .ocr_queue import eligible


class StoreDoc:
    def __init__(self, client, database, *, ocr_enabled=False):
        from pymongo.write_concern import WriteConcern

        self.client = client
        db = client.get_database(database, write_concern=WriteConcern("majority"))
        self.receipts = db["receipts"]
        self.sources = db["sources"]
        self.counters = db["counters"]
        self.reservations = db["source_reservations"]
        self.ocr_outbox = db["ocr_outbox"] if ocr_enabled else None

    def prepare(self):
        if not self.client.admin.command("hello").get("setName"):
            raise ReceiverError("StoreDoc must be an unsharded replica set")
        self.receipts.create_index(
            [("origin", 1), ("message_id", 1)], name="origin_message_id", unique=True,
            partialFilterExpression={"message_id": {"$type": "string"}},
        )
        self.sources.create_index("receipt_id")
        self.sources.create_index("file.sha256")
        self.reservations.create_index([("message_id", 1), ("attachment_index", 1)], unique=True)
        if self.ocr_outbox is not None:
            self.ocr_outbox.create_index([("available_at", 1), ("_id", 1)])
        for collection in ("receipts", "sources"):
            self.counters.update_one(
                {"_id": collection}, {"$setOnInsert": {"sequence": 0}}, upsert=True
            )

    def processed(self, message_ids):
        cursor = self.receipts.find(
            {"origin": "gmail", "message_id": {"$in": message_ids}},
            {"_id": 0, "message_id": 1},
        )
        return {row["message_id"] for row in cursor}

    def _transaction(self, write):
        from pymongo import timeout
        from pymongo.read_concern import ReadConcern
        from pymongo.write_concern import WriteConcern

        with timeout(15), self.client.start_session() as session:
            return session.with_transaction(
                write, read_concern=ReadConcern("snapshot"), write_concern=WriteConcern("majority")
            )

    def _next_id(self, collection, session):
        from pymongo import ReturnDocument

        return self.counters.find_one_and_update(
            {"_id": collection}, {"$inc": {"sequence": 1}},
            return_document=ReturnDocument.AFTER, session=session,
        )["sequence"]

    def reserve_source(self, message_id, attachment_index):
        receipt_match = {"origin": "gmail", "message_id": message_id}
        attachment_match = {"message_id": message_id, "attachment_index": attachment_index}

        def write(session):
            if self.receipts.find_one(receipt_match, {"_id": 1}, session=session):
                return None
            reservation = self.reservations.find_one(attachment_match, {"_id": 1}, session=session)
            if reservation is not None:
                return reservation["_id"]
            source_id = self._next_id("sources", session)
            self.reservations.insert_one(dict(attachment_match, _id=source_id), session=session)
            return source_id

        return self._transaction(write)

    def register(self, receipt, files):
        from pymongo.errors import DuplicateKeyError

        match = {"origin": receipt["origin"], "message_id": receipt["message_id"]}

        def write(session):
            if self.receipts.find_one(match, {"_id": 1}, session=session):
                return False
            receipt_id = self._next_id("receipts", session)
            self.receipts.insert_one(
                dict(receipt, _id=receipt_id, processed_at=datetime.now(timezone.utc)),
                session=session,
            )
            if files:
                self.sources.insert_many(
                    [
                        {"_id": source_id, "receipt_id": receipt_id, "file": file}
                        for source_id, file in files
                    ],
                    session=session,
                )
                if self.ocr_outbox is not None:
                    # Only this transaction's new originals are eligible. No network I/O here.
                    now = datetime.now(timezone.utc)
                    jobs = [{"_id": sid, "available_at": now} for sid, file in files if eligible(file)]
                    if jobs:
                        self.ocr_outbox.insert_many(jobs, session=session)
            self.reservations.delete_many({"message_id": receipt["message_id"]}, session=session)
            return True

        try:
            return self._transaction(write)
        except DuplicateKeyError:
            if self.receipts.find_one(match, {"_id": 1}):
                return False
            raise


def storedoc_client():
    from pymongo import MongoClient

    hosts = [host.strip() for host in os.environ["RECEIVER_STOREDOC_HOSTS"].split(",")]
    if not all(re.fullmatch(r"[a-z0-9.-]+:27018", host) for host in hosts):
        raise ReceiverError("use StoreDoc host FQDNs with port 27018")
    return MongoClient(
        hosts, username=os.environ["RECEIVER_STOREDOC_USER"],
        password=os.environ["RECEIVER_STOREDOC_PASSWORD"],
        authSource=os.environ["RECEIVER_STOREDOC_DATABASE"],
        tls=True, tlsCAFile=str(Path(__file__).resolve().parents[1] / "RootCA.pem"),
        serverSelectionTimeoutMS=5000, timeoutMS=10000, maxPoolSize=4,
    )
