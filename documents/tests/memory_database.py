"""Single-process PyMongo test double for the queries used by the publisher."""

from contextlib import nullcontext
from copy import deepcopy

from bson import ObjectId
from pymongo.errors import CollectionInvalid, DuplicateKeyError
from pymongo.results import InsertOneResult, UpdateResult


def _get(row, path, default=None):
    for key in path.split("."):
        if not isinstance(row, dict) or key not in row:
            return default
        row = row[key]
    return row


def _set(row, path, value):
    *parts, key = path.split(".")
    for part in parts:
        row = row.setdefault(part, {})
    row[key] = value


def _matches(row, query):
    for path, target in (query or {}).items():
        value = _get(row, path)
        if isinstance(target, dict) and "$in" in target:
            if value not in target["$in"]:
                return False
        elif value != target:
            return False
    return True


def _project(row, projection):
    if not projection:
        return deepcopy(row)
    if not isinstance(projection, dict):
        projection = dict.fromkeys(projection, 1)
    if not any(projection.values()):
        return deepcopy({k: v for k, v in row.items() if k not in projection})
    out, missing = {}, object()
    for path, include in {"_id": 1, **projection}.items():
        value = _get(row, path, missing)
        if include and value is not missing:
            _set(out, path, deepcopy(value))
    return out


class _Cursor:
    def __init__(self, rows, projection):
        self.rows = rows
        self.projection = projection

    def sort(self, keys, direction=None):
        if isinstance(keys, str):
            keys = [(keys, direction)]
        for field, order in reversed(keys):
            self.rows.sort(key=lambda row: _get(row, field), reverse=order == -1)
        return self

    def __iter__(self):
        return (_project(row, self.projection) for row in self.rows)


class _Collection:
    def __init__(self):
        self.rows = {}
        self.indexes = {"_id_": {"key": [("_id", 1)]}}
        self.created = False

    def index_information(self):
        return deepcopy(self.indexes)

    def _check(self, row, index, exclude=None):
        partial = index.get("partialFilterExpression")
        if not index.get("unique") or not _matches(row, partial):
            return
        for key, other in self.rows.items():
            if key != exclude and _matches(other, partial) and all(
                _get(row, path) == _get(other, path) for path, _ in index["key"]
            ):
                raise DuplicateKeyError("duplicate unique key", code=11000)

    def create_index(self, keys, **options):
        keys = list(keys.items()) if isinstance(keys, dict) else list(keys)
        name = options.pop("name", "_".join(f"{k}_{v}" for k, v in keys))
        index = {"key": keys, **options}
        for key, row in self.rows.items():
            self._check(row, index, key)
        self.indexes[name] = index
        self.created = True
        return name

    def find(self, filter=None, projection=None, *, session=None):
        return _Cursor([r for r in self.rows.values() if _matches(r, filter)], projection)

    def find_one(self, filter=None, projection=None, *, sort=None, session=None):
        cursor = self.find(filter, projection, session=session)
        if sort:
            cursor.sort(sort)
        return next(iter(cursor), None)

    def insert_one(self, document, *, session=None):
        key = document.setdefault("_id", ObjectId())
        if key in self.rows:
            raise DuplicateKeyError("duplicate _id", code=11000)
        for index in self.indexes.values():
            self._check(document, index)
        self.rows[key] = deepcopy(document)
        self.created = True
        return InsertOneResult(key, True)

    def insert_many(self, documents, *, session=None):
        for row in documents:
            self.insert_one(row, session=session)

    def replace_one(self, filter, replacement, *, upsert=False, session=None):
        old = self.find_one(filter)
        if old is None:
            if not upsert:
                return UpdateResult({"n": 0, "nModified": 0}, True)
            new = self.insert_one(replacement)
            return UpdateResult({"n": 1, "nModified": 0, "upserted": new.inserted_id}, True)
        row = {"_id": old["_id"], **deepcopy(replacement)}
        if row["_id"] != old["_id"]:
            raise ValueError("immutable _id")
        for index in self.indexes.values():
            self._check(row, index, old["_id"])
        self.rows[row["_id"]] = row
        return UpdateResult({"n": 1, "nModified": int(row != old)}, True)

    def update_one(self, filter, update, *, upsert=False, session=None):
        old = self.find_one(filter)
        row = deepcopy(filter if old is None else old)
        for op, changes in update.items():
            if op == "$setOnInsert" and old is not None:
                continue
            if op not in ("$set", "$inc", "$setOnInsert"):
                raise NotImplementedError(op)
            for path, value in changes.items():
                _set(row, path, _get(row, path, 0) + value if op == "$inc" else value)
        return self.replace_one(filter, row, upsert=upsert, session=session)

    def find_one_and_update(self, filter, update, *, upsert=False, return_document=False, session=None):
        old = self.find_one(filter)
        result = self.update_one(filter, update, upsert=upsert, session=session)
        key = old["_id"] if old else result.upserted_id
        return self.find_one({"_id": key}) if return_document else old


class MemoryDatabase:
    name = "synthetic"

    def __init__(self):
        self.client = self
        self._collections = {}

    def __getitem__(self, name):
        return self._collections.setdefault(name, _Collection())

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def list_collection_names(self):
        return [name for name, coll in self._collections.items() if coll.created]

    def create_collection(self, name):
        if self[name].created:
            raise CollectionInvalid("collection exists")
        self[name].created = True
        return self[name]

    def start_session(self):
        return nullcontext(self)

    def with_transaction(self, callback, **kwargs):
        # Keep collection identity and any injected failures on rollback.
        before = {name: deepcopy((c.rows, c.indexes, c.created))
                  for name, c in self._collections.items()}
        try:
            return callback(self)
        except BaseException:
            for name, coll in self._collections.items():
                coll.rows, coll.indexes, coll.created = before.get(name, ({}, _Collection().indexes, False))
            raise
