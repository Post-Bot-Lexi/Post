"""Mongo-backed Drafts/Reminders with transient in-memory support tables.

Only two physical MongoDB collections are ever used:
  * drafts   (legacy logical table b2_post_drafts)
  * reminders (legacy logical table b2_alarms)

Every other legacy table/collection is served from process memory and is never
created in MongoDB. Those transient records reset when the bot process restarts.
"""
import copy
import threading
from dataclasses import dataclass
from types import SimpleNamespace

from pymongo import MongoClient, ASCENDING, ReturnDocument
from pymongo.errors import PyMongoError


@dataclass
class QueryResult:
    data: list
    count: int | None = None


def _get_path(doc, path, default=None):
    value = doc
    for part in str(path).split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def _set_path(doc, path, value):
    parts = str(path).split(".")
    target = doc
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = copy.deepcopy(value)


def _unset_path(doc, path):
    parts = str(path).split(".")
    target = doc
    for part in parts[:-1]:
        target = target.get(part)
        if not isinstance(target, dict):
            return
    if isinstance(target, dict):
        target.pop(parts[-1], None)


def _matches(doc, query):
    for key, expected in (query or {}).items():
        if key == "$or":
            if not any(_matches(doc, part) for part in expected):
                return False
            continue
        if key == "$and":
            if not all(_matches(doc, part) for part in expected):
                return False
            continue
        actual = _get_path(doc, key, None)
        if isinstance(expected, dict) and any(str(op).startswith("$") for op in expected):
            for op, wanted in expected.items():
                if op == "$exists":
                    exists = _get_path(doc, key, _MISSING) is not _MISSING
                    if exists != bool(wanted):
                        return False
                elif op == "$ne":
                    if actual == wanted:
                        return False
                elif op == "$in":
                    if actual not in wanted:
                        return False
                elif op == "$nin":
                    if actual in wanted:
                        return False
                elif op == "$lte":
                    if actual is None or actual > wanted:
                        return False
                elif op == "$lt":
                    if actual is None or actual >= wanted:
                        return False
                elif op == "$gte":
                    if actual is None or actual < wanted:
                        return False
                elif op == "$gt":
                    if actual is None or actual <= wanted:
                        return False
                elif op == "$eq":
                    if actual != wanted:
                        return False
                else:
                    return False
        elif actual != expected:
            return False
    return True


_MISSING = object()


def _apply_update(doc, update, inserting=False):
    if not any(str(k).startswith("$") for k in update):
        replacement = copy.deepcopy(update)
        doc.clear()
        doc.update(replacement)
        return
    for key, value in update.items():
        if key == "$set" or (key == "$setOnInsert" and inserting):
            for field, item in value.items():
                _set_path(doc, field, item)
        elif key == "$unset":
            for field in value:
                _unset_path(doc, field)
        elif key == "$inc":
            for field, amount in value.items():
                _set_path(doc, field, (_get_path(doc, field, 0) or 0) + amount)
        elif key == "$max":
            for field, item in value.items():
                current = _get_path(doc, field, _MISSING)
                if current is _MISSING or current < item:
                    _set_path(doc, field, item)
        elif key == "$push":
            for field, item in value.items():
                arr = _get_path(doc, field)
                if not isinstance(arr, list):
                    arr = []
                arr.append(copy.deepcopy(item))
                _set_path(doc, field, arr)
        elif key == "$addToSet":
            for field, item in value.items():
                arr = _get_path(doc, field)
                if not isinstance(arr, list):
                    arr = []
                if item not in arr:
                    arr.append(copy.deepcopy(item))
                _set_path(doc, field, arr)


class _MemoryCursor:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, spec):
        if isinstance(spec, str):
            spec = [(spec, 1)]
        for field, direction in reversed(list(spec or [])):
            self.rows.sort(key=lambda row: (_get_path(row, field) is None, _get_path(row, field)),
                           reverse=int(direction) < 0)
        return self

    def limit(self, amount):
        if int(amount) > 0:
            self.rows = self.rows[:int(amount)]
        return self

    def __iter__(self):
        return iter(self.rows)


class _MemoryCollection:
    def __init__(self):
        self._rows = []
        self._lock = threading.RLock()

    def create_index(self, *args, **kwargs):
        return kwargs.get("name", "memory_index")

    def find(self, query=None, projection=None):
        with self._lock:
            rows = [copy.deepcopy(row) for row in self._rows if _matches(row, query or {})]
        if projection:
            include = [k for k, v in projection.items() if v]
            exclude = [k for k, v in projection.items() if not v]
            if include:
                rows = [{k: _get_path(row, k) for k in include if _get_path(row, k, _MISSING) is not _MISSING}
                        for row in rows]
            elif exclude:
                for row in rows:
                    for key in exclude:
                        _unset_path(row, key)
        return _MemoryCursor(rows)

    def find_one(self, query=None, projection=None, sort=None):
        cursor = self.find(query, projection)
        if sort:
            cursor.sort(sort)
        rows = list(cursor.limit(1))
        return rows[0] if rows else None

    def count_documents(self, query=None):
        with self._lock:
            return sum(1 for row in self._rows if _matches(row, query or {}))

    def insert_many(self, documents):
        docs = [copy.deepcopy(d) for d in documents]
        with self._lock:
            self._rows.extend(docs)
        return SimpleNamespace(inserted_ids=[d.get("_id") for d in docs])

    def insert_one(self, document):
        doc = copy.deepcopy(document)
        with self._lock:
            self._rows.append(doc)
        return SimpleNamespace(inserted_id=doc.get("_id"))

    def update_one(self, query, update, upsert=False):
        with self._lock:
            for row in self._rows:
                if _matches(row, query):
                    before = copy.deepcopy(row)
                    _apply_update(row, update)
                    return SimpleNamespace(matched_count=1, modified_count=int(before != row), upserted_id=None)
            if upsert:
                seed = {k: v for k, v in query.items() if not str(k).startswith("$") and not isinstance(v, dict)}
                _apply_update(seed, update, inserting=True)
                self._rows.append(seed)
                return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=seed.get("_id"))
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

    def update_many(self, query, update):
        matched = modified = 0
        with self._lock:
            for row in self._rows:
                if _matches(row, query):
                    matched += 1
                    before = copy.deepcopy(row)
                    _apply_update(row, update)
                    modified += int(before != row)
        return SimpleNamespace(matched_count=matched, modified_count=modified)

    def replace_one(self, query, replacement, upsert=False):
        replacement = copy.deepcopy(replacement)
        with self._lock:
            for i, row in enumerate(self._rows):
                if _matches(row, query):
                    if "_id" not in replacement and "_id" in row:
                        replacement["_id"] = row["_id"]
                    changed = row != replacement
                    self._rows[i] = replacement
                    return SimpleNamespace(matched_count=1, modified_count=int(changed), upserted_id=None)
            if upsert:
                self._rows.append(replacement)
                return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=replacement.get("_id"))
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

    def delete_many(self, query):
        with self._lock:
            before = len(self._rows)
            self._rows = [row for row in self._rows if not _matches(row, query or {})]
            deleted = before - len(self._rows)
        return SimpleNamespace(deleted_count=deleted)

    def delete_one(self, query):
        with self._lock:
            for i, row in enumerate(self._rows):
                if _matches(row, query or {}):
                    self._rows.pop(i)
                    return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    def find_one_and_update(self, query, update, sort=None, return_document=ReturnDocument.BEFORE, **kwargs):
        with self._lock:
            matches = [row for row in self._rows if _matches(row, query)]
            if sort:
                cursor = _MemoryCursor(matches).sort(sort)
                matches = list(cursor)
            if not matches:
                return None
            row = matches[0]
            before = copy.deepcopy(row)
            _apply_update(row, update)
            return copy.deepcopy(row if return_document == ReturnDocument.AFTER else before)


class _MemoryDatabase:
    """Unknown/legacy logical collections are isolated to process memory."""
    def __init__(self):
        self._collections = {}
        self._lock = threading.RLock()

    def __getitem__(self, name):
        with self._lock:
            if name not in self._collections:
                self._collections[name] = _MemoryCollection()
            return self._collections[name]


class _DatabaseRouter:
    def __init__(self, mongo_db):
        self._mongo_db = mongo_db
        self._memory_db = _MemoryDatabase()
        self._aliases = {"b2_post_drafts": "drafts", "b2_alarms": "reminders"}
        self._durable_collections = {"drafts", "reminders", "process_cancel_fences"}

    def __getitem__(self, name):
        physical = self._aliases.get(name, name)
        if physical in self._durable_collections:
            return self._mongo_db[physical]
        return self._memory_db[physical]


class _NotFilter:
    def __init__(self, query):
        self.query = query

    def is_(self, field, value):
        if str(value).lower() == "null":
            self.query._filters[field] = {"$exists": True, "$ne": None}
        else:
            self.query._filters[field] = {"$ne": value}
        return self.query


class MongoQuery:
    def __init__(self, store, table):
        self.store = store
        self.table = table
        self._filters = {}
        self._operation = "select"
        self._payload = None
        self._projection = None
        self._sort = []
        self._limit = None
        self._count = False
        self._upsert = False
        self._conflict = None
        self.not_ = _NotFilter(self)

    def select(self, columns="*", count=None, **kwargs):
        self._operation = "select"
        self._count = count == "exact"
        if columns and columns != "*":
            self._projection = {field.strip(): 1 for field in str(columns).split(",") if field.strip()}
            self._projection["_id"] = 0
        return self

    def eq(self, field, value):
        self._filters[field] = value
        return self

    def neq(self, field, value):
        self._filters[field] = {"$ne": value}
        return self

    def lte(self, field, value):
        current = self._filters.get(field, {})
        if not isinstance(current, dict):
            current = {"$eq": current}
        current["$lte"] = value
        self._filters[field] = current
        return self

    def gte(self, field, value):
        current = self._filters.get(field, {})
        if not isinstance(current, dict):
            current = {"$eq": current}
        current["$gte"] = value
        self._filters[field] = current
        return self

    def in_(self, field, values):
        self._filters[field] = {"$in": list(values)}
        return self

    def order(self, field, desc=False, **kwargs):
        self._sort.append((field, -1 if desc else 1))
        return self

    def limit(self, count):
        self._limit = max(0, int(count))
        return self

    def update(self, payload):
        self._operation, self._payload = "update", dict(payload)
        return self

    def upsert(self, payload, on_conflict=None):
        self._operation, self._payload = "upsert", dict(payload)
        self._upsert = True
        self._conflict = (on_conflict or "_id").split(",")[0].strip()
        return self

    def insert(self, payload):
        self._operation, self._payload = "insert", payload
        return self

    def delete(self):
        self._operation = "delete"
        return self

    def execute(self):
        collection = self.store.db[self.table]
        filt = dict(self._filters)
        try:
            if self._operation == "select":
                total = collection.count_documents(filt) if self._count else None
                cursor = collection.find(filt, self._projection)
                if self._sort:
                    cursor = cursor.sort(self._sort)
                if self._limit is not None:
                    cursor = cursor.limit(self._limit)
                rows = list(cursor)
                for row in rows:
                    row.pop("_id", None)
                return QueryResult(rows, total)
            if self._operation == "insert":
                docs = self._payload if isinstance(self._payload, list) else [self._payload]
                if docs:
                    collection.insert_many([dict(d) for d in docs])
                return QueryResult([dict(d) for d in docs])
            if self._operation == "upsert":
                payload = dict(self._payload)
                key = self._conflict or "_id"
                if key not in payload:
                    raise ValueError(f"upsert payload must include conflict key: {key}")
                collection.update_one({key: payload[key]}, {"$set": payload}, upsert=True)
                return QueryResult([payload])
            if self._operation == "update":
                result = collection.update_many(filt, {"$set": dict(self._payload)})
                return QueryResult([], result.modified_count)
            if self._operation == "delete":
                result = collection.delete_many(filt)
                return QueryResult([], result.deleted_count)
            raise ValueError(f"Unsupported operation: {self._operation}")
        except PyMongoError:
            raise


class MongoStorage:
    """Only drafts/reminders persist; all other bot state is transient."""
    def __init__(self, uri, database):
        if not uri:
            raise ValueError("MONGODB_URI is required")
        self.client = MongoClient(uri, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000,
                                  socketTimeoutMS=15000, appname="PostTelegramBot")
        self.raw_db = self.client[database]
        self.db = _DatabaseRouter(self.raw_db)
        self._index_lock = threading.Lock()
        self._indexes_ready = False
        self._ensure_indexes()

    def table(self, name):
        self._ensure_indexes()
        return MongoQuery(self, name)

    def _ensure_indexes(self):
        # Index permissions may be restricted on Atlas users. Index creation must
        # not prevent the application from connecting and saving documents.
        # Log failures individually; data operations still use the configured DB.
        with self._index_lock:
            if self._indexes_ready:
                return
            indexes = (
                ("drafts", [("id", ASCENDING)], "uniq_draft_id"),
                ("reminders", [("alarm_id", ASCENDING)], "uniq_reminder_alarm_id"),
                ("process_cancel_fences", [("uid", ASCENDING)], "uniq_process_cancel_fence_uid"),
            )
            for collection, keys, name in indexes:
                try:
                    self.raw_db[collection].create_index(keys, unique=True, name=name)
                except Exception as exc:
                    print(f"MONGODB INDEX WARNING collection={collection} name={name}: {exc}", flush=True)
            self._indexes_ready = True

    def close(self):
        self.client.close()
