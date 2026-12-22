"""In-memory one-shot task queue for the single Post bot.

Only drafts and reminders are persistent in MongoDB. Delivery jobs, transient
cleanup jobs, and snooze execution state stay in process memory and are rebuilt
from reminder records when the bot starts.
"""
import uuid
from datetime import datetime, timezone, timedelta
from pymongo import ASCENDING, ReturnDocument

COLLECTION = "runtime_scheduled_tasks"
MAX_ATTEMPTS = 8
LEASE_SECONDS = 180


def _now():
    return datetime.now(timezone.utc)


def ensure_indexes(db):
    tasks = db[COLLECTION]
    tasks.create_index([("task_key", ASCENDING)], unique=True, name="uniq_shared_task_key")
    tasks.create_index([("status", ASCENDING), ("available_at", ASCENDING), ("created_at", ASCENDING)], name="shared_tasks_ready")
    tasks.create_index([("status", ASCENDING), ("lease_until", ASCENDING)], name="shared_tasks_lease")
    tasks.create_index([("task_type", ASCENDING), ("status", ASCENDING)], name="shared_tasks_type_status")
    # Completed one-off tasks are operational history, not permanent user data.
    # Keep a short diagnostic window and let MongoDB expire them automatically.
    tasks.create_index([("completed_at", ASCENDING)], expireAfterSeconds=86400, name="shared_tasks_completed_ttl")


def enqueue(db, task_key, task_type, payload, available_at=None):
    """Idempotently add a JSON-serializable task; return its stable key."""
    if not task_key or not task_type:
        raise ValueError("task_key and task_type are required")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dictionary")
    now = _now()
    due = available_at or now
    if not isinstance(due, datetime):
        raise TypeError("available_at must be a datetime")
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    due = due.astimezone(timezone.utc)
    ensure_indexes(db)
    db[COLLECTION].update_one(
        {"task_key": str(task_key)},
        {"$setOnInsert": {
            "task_key": str(task_key), "task_type": str(task_type),
            "payload": payload, "status": "queued",
            "attempts": 0, "created_at": now, "available_at": due,
            "lease_until": now, "last_error": None,
        }},
        upsert=True,
    )
    return str(task_key)


def claim(db, worker_id, supported_types, lease_seconds=LEASE_SECONDS):
    """Atomically claim one compatible task; fencing token prevents stale writes."""
    now = _now()
    supported_types = list(dict.fromkeys(str(t) for t in supported_types))
    if not supported_types:
        return None
    jobs = db[COLLECTION]
    # Claim directly in one atomic operation; do not run a separate
    # cleanup/update query every time the scheduler wakes.
    token = uuid.uuid4().hex
    return jobs.find_one_and_update(
        {"task_type": {"$in": supported_types},
         "$or": [
             {"status": "queued", "available_at": {"$lte": now}},
             {"status": "processing", "lease_until": {"$lte": now}, "attempts": {"$lt": MAX_ATTEMPTS}},
         ]},
        {"$set": {"status": "processing", "worker_id": str(worker_id),
                  "claim_token": token, "lease_until": now + timedelta(seconds=max(30, int(lease_seconds))),
                  "started_at": now, "updated_at": now},
         "$inc": {"attempts": 1}},
        sort=[("created_at", ASCENDING)],
        return_document=ReturnDocument.AFTER,
    )


def renew(db, task_key, claim_token, lease_seconds=LEASE_SECONDS):
    now = _now()
    result = db[COLLECTION].update_one(
        {"task_key": str(task_key), "status": "processing", "claim_token": str(claim_token)},
        {"$set": {"lease_until": now + timedelta(seconds=max(30, int(lease_seconds))),
                  "heartbeat_at": now, "updated_at": now}},
    )
    return result.modified_count == 1


def complete(db, task_key, claim_token, result=None):
    now = _now()
    update = {"$set": {"status": "done", "completed_at": now, "lease_until": now, "updated_at": now},
              "$unset": {"worker_id": "", "claim_token": ""}}
    if result is not None:
        update["$set"]["result"] = result
    changed = db[COLLECTION].update_one(
        {"task_key": str(task_key), "status": "processing", "claim_token": str(claim_token)}, update,
    )
    return changed.modified_count == 1


def retry(db, task_key, claim_token, error, attempts):
    now = _now()
    if int(attempts or 0) >= MAX_ATTEMPTS:
        status, delay = "failed", 0
    else:
        status, delay = "queued", min(300, 2 ** min(max(1, int(attempts or 1)), 8))
    changed = db[COLLECTION].update_one(
        {"task_key": str(task_key), "status": "processing", "claim_token": str(claim_token)},
        {"$set": {"status": status, "available_at": now + timedelta(seconds=delay),
                  "lease_until": now, "last_error": str(error)[:1000], "updated_at": now},
         "$unset": {"worker_id": "", "claim_token": ""}},
    )
    return changed.modified_count == 1

def next_wakeup_at(db, supported_types):
    """Return the next queued-task due time or processing-lease expiry.

    The worker uses this only after an empty claim, then sleeps until this time
    or a MongoDB change-stream notification arrives.
    """
    now = _now()
    types = list(dict.fromkeys(str(t) for t in supported_types))
    if not types:
        return None
    jobs = db[COLLECTION]
    # One in-memory queue read supplies both queued-task and lease timings.
    # This avoids separate lookups for each scheduler wake-up.
    pending = jobs.find({
        "task_type": {"$in": types},
        "$or": [
            {"status": "queued", "available_at": {"$gt": now}},
            {"status": "processing", "lease_until": {"$gt": now}},
        ],
    })
    candidates = []
    for task in pending:
        due = task.get("available_at") if task.get("status") == "queued" else task.get("lease_until")
        if due:
            if isinstance(due, str):
                due = datetime.fromisoformat(due.replace('Z', '+00:00'))
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
            elif not isinstance(due, datetime):
                continue
            candidates.append(due.astimezone(timezone.utc))
    return min(candidates) if candidates else None

