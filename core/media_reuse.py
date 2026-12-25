"""Bot-scoped Telegram IDs for the rare operations that change a media type."""
from collections import OrderedDict
from contextlib import contextmanager
from hashlib import sha256
from threading import Lock

_store = None
_ids = OrderedDict()
_guard = Lock()
_stripes = [Lock() for _ in range(64)]


def configure(collection):
    global _store
    _store = collection
    with _guard:
        _ids.clear()


def _remember(key, file_id):
    with _guard:
        _ids[key] = file_id
        _ids.move_to_end(key)
        if len(_ids) > 1024:
            _ids.popitem(last=False)


@contextmanager
def conversion(token, kind, source_id):
    """Let the first sender upload. Other destinations reuse its confirmed ID."""
    bot_id = token.partition(":")[0]
    key = sha256(f"{bot_id}/{kind}/{source_id}".encode()).hexdigest()
    with _guard:
        cached = _ids.get(key)
    if cached:
        yield cached, None
        return
    lock = _stripes[int(key[:4], 16) % len(_stripes)]
    lock.acquire()
    try:
        with _guard:
            cached = _ids.get(key)
        if not cached and _store is not None:
            row = _store.find_one({"_id": key}, {"file_id": 1})
            if row and row.get("file_id"):
                cached = row["file_id"]
                _remember(key, cached)
        if cached:
            lock.release()
            lock = None
            yield cached, None
            return

        def confirm(file_id):
            if not file_id:
                return
            _remember(key, file_id)
            if _store is not None:
                try:
                    _store.update_one({"_id": key}, {"$set": {"file_id": file_id}}, upsert=True)
                except Exception as exc:
                    # Never turn a confirmed send into an ambiguous delivery.
                    print(f"Media ID cache write failed: {type(exc).__name__}", flush=True)
        yield None, confirm
    finally:
        if lock is not None:
            lock.release()
