"""Repeated multi-post publishing with per-round inline-button URL updates."""
from core import delivery_pin, telegram_limits
import copy
import concurrent.futures
import html
import re
import secrets
import threading
import time
import os
import unicodedata
from urllib.parse import urlsplit
from features import destination_picker as _destination_picker
from datetime import datetime, timezone

try:
    from pymongo import MongoClient, UpdateOne
except Exception:
    MongoClient = None
    UpdateOne = None

_LOCK = threading.RLock()
_STATES = {}
_MAX_POSTS = 5
_FIXED_DESTINATIONS = tuple(int(value.strip()) for value in os.environ.get("ANIME_DESTINATION_ID", "").split(",") if value.strip())
_DB_CLIENT = None
_DB_COLLECTION = None
_QUEUE_COLLECTION = None
_QUEUE_ITEMS_COLLECTION = None
_GENERATED_LINK_COLLECTION = None

def _session_collection():
    global _DB_CLIENT, _DB_COLLECTION
    if _DB_COLLECTION is not None:
        return _DB_COLLECTION
    uri = os.environ.get("MONGODB_URI", "").strip()
    database = os.environ.get("MONGODB_DATABASE", "").strip()  # Use Render-configured database.
    # Anime processing sessions are runtime state, not shared bot data.
    # Keep each bot's active process in its own collection while drafts and
    # other persistent user data continue using the shared collections.
    instance_id = re.sub(
        r"[^a-z0-9_-]", "",
        os.environ.get("BOT_INSTANCE_ID", "primary").strip().lower(),
    ) or "primary"
    collection_name = "anime_sessions" if instance_id == "primary" else f"bot_{instance_id}__anime_sessions"
    if not uri or not database or MongoClient is None:
        return None
    try:
        _DB_CLIENT = MongoClient(uri, serverSelectionTimeoutMS=3000, connectTimeoutMS=3000, appname="PostAnimeSession")
        _DB_COLLECTION = _DB_CLIENT[database][collection_name]
        # Anime sessions can hold hundreds/thousands of links. Never expire
        # collected links automatically; completed/cancelled flows delete them.
        # Remove the old 24-hour TTL index and keep a normal updated_at index.
        existing_indexes = _DB_COLLECTION.index_information()
        if existing_indexes.get("anime_session_ttl"):
            _DB_COLLECTION.drop_index("anime_session_ttl")
        if "anime_session_updated_at" not in existing_indexes:
            _DB_COLLECTION.create_index("updated_at", name="anime_session_updated_at")
        return _DB_COLLECTION
    except Exception as exc:
        print(f"ANIME SESSION DB INIT ERROR: {exc}", flush=True)
        _DB_CLIENT = _DB_COLLECTION = None
        return None

def _bson_safe_state(value):
    """Normalize nested session payloads to BSON-safe values."""
    if isinstance(value, dict):
        return {
            str(key): _bson_safe_state(item)
            for key, item in value.items()
            if not (item.__class__.__name__ == "Default" and item.__class__.__module__.startswith("aiogram"))
        }
    if isinstance(value, list):
        return [_bson_safe_state(item) for item in value if not (item.__class__.__name__ == "Default" and item.__class__.__module__.startswith("aiogram"))]
    if isinstance(value, tuple):
        return [_bson_safe_state(item) for item in value if not (item.__class__.__name__ == "Default" and item.__class__.__module__.startswith("aiogram"))]
    if value.__class__.__name__ == "Default" and value.__class__.__module__.startswith("aiogram"):
        return None
    return value

def _restore_session_state(state):
    """Restore episode-number keys for the in-memory range-link map after Mongo load."""
    if not isinstance(state, dict):
        return state
    links = state.get("range_episode_links")
    if isinstance(links, dict):
        restored = {}
        for key, value in links.items():
            try:
                restored[int(key)] = value
            except (TypeError, ValueError):
                restored[key] = value
        state["range_episode_links"] = restored
    return state

def _persist_state(uid, state):
    collection = _session_collection()
    if collection is None:
        print(f"ANIME SESSION DB UNAVAILABLE uid={uid}", flush=True)
        return False
    try:
        collection.update_one({"_id": str(int(uid))}, {"$set": {"state": _bson_safe_state(copy.deepcopy(state)), "updated_at": datetime.now(timezone.utc)}}, upsert=True)
        return True
    except Exception as exc:
        print(f"ANIME SESSION SAVE ERROR uid={uid}: {exc}", flush=True)
        return False

def _delete_saved_state(uid):
    collection = _session_collection()
    if collection is not None:
        try:
            collection.delete_one({"_id": str(int(uid))})
        except Exception as exc:
            print(f"ANIME SESSION DELETE ERROR uid={uid}: {exc}", flush=True)
    _STATES.pop(int(uid), None)


def _anime_queue_collection():
    """Return the durable queue collection alongside this bot's Anime sessions."""
    global _QUEUE_COLLECTION
    if _QUEUE_COLLECTION is not None:
        return _QUEUE_COLLECTION
    sessions = _session_collection()
    if sessions is None:
        return None
    try:
        name = str(sessions.name)
        suffix = "anime_sessions"
        prefix = name[:-len(suffix)] if name.endswith(suffix) else ""
        _QUEUE_COLLECTION = sessions.database[prefix + "anime_task_queues"]
        return _QUEUE_COLLECTION
    except Exception as exc:
        print(f"ANIME QUEUE DB INIT ERROR: {exc}", flush=True)
        return None


def _anime_queue_items_collection():
    global _QUEUE_ITEMS_COLLECTION
    if _QUEUE_ITEMS_COLLECTION is not None:
        return _QUEUE_ITEMS_COLLECTION
    queue = _anime_queue_collection()
    if queue is None:
        return None
    try:
        name = str(queue.name)
        suffix = "anime_task_queues"
        prefix = name[:-len(suffix)] if name.endswith(suffix) else ""
        _QUEUE_ITEMS_COLLECTION = queue.database[prefix + "anime_task_queue_items"]
        _QUEUE_ITEMS_COLLECTION.create_index(
            [("uid", 1), ("sequence", 1)],
            name="anime_task_queue_order",
        )
        return _QUEUE_ITEMS_COLLECTION
    except Exception as exc:
        print(f"ANIME QUEUE ITEMS DB INIT ERROR: {exc}", flush=True)
        return None


def _anime_queue_migrate_legacy(uid):
    collection = _anime_queue_collection()
    items = _anime_queue_items_collection()
    if collection is None or items is None:
        return False
    try:
        uid = int(uid)
        record = collection.find_one({"_id": str(uid)}) or {}
        legacy_tasks = record.get("tasks")
        if not isinstance(legacy_tasks, list):
            return True
        for sequence, task in enumerate(legacy_tasks, 1):
            if not isinstance(task, dict):
                continue
            task = copy.deepcopy(task)
            task_id = str(task.get("animeT_task_id") or f"legacy-{sequence}")
            task["animeT_task_id"] = task_id
            items.update_one(
                {"_id": f"{uid}:{task_id}"},
                {"$set": {
                    "uid": uid,
                    "sequence": sequence,
                    "task": _bson_safe_state(task),
                }},
                upsert=True,
            )
        collection.update_one(
            {"_id": str(uid)},
            {
                "$set": {
                    "task_count": len(legacy_tasks),
                    "next_sequence": len(legacy_tasks),
                },
                "$unset": {"tasks": ""},
            },
        )
        return True
    except Exception as exc:
        print(f"ANIME QUEUE LEGACY MIGRATION ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_queue_count(uid):
    items = _anime_queue_items_collection()
    if items is None or not _anime_queue_migrate_legacy(uid):
        return None
    try:
        return int(items.count_documents({"uid": int(uid)}))
    except Exception as exc:
        print(f"ANIME QUEUE COUNT ERROR uid={uid}: {exc}", flush=True)
        return None


def _anime_queue_peek(uid):
    items = _anime_queue_items_collection()
    if items is None or not _anime_queue_migrate_legacy(uid):
        return None
    try:
        record = items.find_one({"uid": int(uid)}, sort=[("sequence", 1)])
        task = (record or {}).get("task")
        return copy.deepcopy(task) if isinstance(task, dict) else None
    except Exception as exc:
        print(f"ANIME QUEUE HEAD LOAD ERROR uid={uid}: {exc}", flush=True)
        return None


def _anime_queue_append(uid, task):
    collection = _anime_queue_collection()
    items = _anime_queue_items_collection()
    if collection is None or items is None or not _anime_queue_migrate_legacy(uid):
        return False
    try:
        uid = int(uid)
        task = copy.deepcopy(task)
        task_id = str(task.get("animeT_task_id") or secrets.token_hex(12))
        task["animeT_task_id"] = task_id
        item_id = f"{uid}:{task_id}"
        if items.find_one({"_id": item_id, "uid": uid}):
            return True
        count = items.count_documents({"uid": uid})
        if count >= 100:
            return False
        header = collection.find_one_and_update(
            {"_id": str(uid)},
            {"$inc": {"next_sequence": 1}},
            upsert=True,
            return_document=True,
        ) or {}
        sequence = max(1, int(header.get("next_sequence") or 1))
        items.update_one(
            {"_id": item_id},
            {"$set": {
                "uid": uid,
                "sequence": sequence,
                "task": _bson_safe_state(task),
            }},
            upsert=True,
        )
        collection.update_one(
            {"_id": str(uid)},
            {"$set": {
                "task_count": count + 1,
                "updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
        return True
    except Exception as exc:
        print(f"ANIME QUEUE APPEND ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_queue_set_status(uid, running=None, active_task_id=None, total_count=None):
    collection = _anime_queue_collection()
    if collection is None:
        return False
    values = {"updated_at": datetime.now(timezone.utc)}
    if running is not None:
        values["running"] = bool(running)
    if active_task_id is not None:
        values["active_task_id"] = str(active_task_id or "")
    if total_count is not None:
        values["total_count"] = int(total_count)
    try:
        collection.update_one({"_id": str(int(uid))}, {"$set": values}, upsert=True)
        return True
    except Exception as exc:
        print(f"ANIME QUEUE STATUS SAVE ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_queue_total(uid, fallback=0):
    collection = _anime_queue_collection()
    if collection is None:
        return int(fallback)
    try:
        record = collection.find_one({"_id": str(int(uid))}) or {}
        return int(record.get("total_count") or fallback)
    except Exception as exc:
        print(f"ANIME QUEUE TOTAL LOAD ERROR uid={uid}: {exc}", flush=True)
        return int(fallback)


def _anime_queue_pop(uid, task_id):
    items = _anime_queue_items_collection()
    collection = _anime_queue_collection()
    if items is None or collection is None or not _anime_queue_migrate_legacy(uid):
        return False
    try:
        result = items.delete_one({
            "_id": f"{int(uid)}:{str(task_id)}",
            "uid": int(uid),
        })
        if not getattr(result, "deleted_count", 1):
            return False
        count = int(items.count_documents({"uid": int(uid)}))
        collection.update_one(
            {"_id": str(int(uid))},
            {"$set": {
                "task_count": count,
                "updated_at": datetime.now(timezone.utc),
                "active_task_id": "",
            }},
        )
        return True
    except Exception as exc:
        print(f"ANIME QUEUE ADVANCE ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_queue_delete_starters(tg, uid):
    items = _anime_queue_items_collection()
    if items is None or not _anime_queue_migrate_legacy(uid):
        return False
    try:
        records = items.find(
            {"uid": int(uid)},
            {"task.animeT_starter_messages": 1},
        )
        for record in records:
            task = record.get("task") or {}
            _animeT_delete_starters(tg, uid, task)
        return True
    except Exception as exc:
        print(f"ANIME QUEUE STARTER CLEANUP ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_queue_clear(uid):
    collection = _anime_queue_collection()
    items = _anime_queue_items_collection()
    if collection is None or items is None:
        print(f"ANIME QUEUE DB UNAVAILABLE uid={uid}; queue clear skipped", flush=True)
        return False
    try:
        items.delete_many({"uid": int(uid)})
        collection.delete_one({"_id": str(int(uid))})
        return True
    except Exception as exc:
        print(f"ANIME QUEUE CLEAR ERROR uid={uid}: {exc}", flush=True)
        return False


def _anime_generated_link_collection():
    global _GENERATED_LINK_COLLECTION
    if _GENERATED_LINK_COLLECTION is not None:
        return _GENERATED_LINK_COLLECTION
    sessions = _session_collection()
    if sessions is None:
        return None
    try:
        name = str(sessions.name)
        suffix = "anime_sessions"
        prefix = name[:-len(suffix)] if name.endswith(suffix) else ""
        collection = sessions.database[prefix + "anime_generated_links"]
        collection.create_index(
            [("uid", 1), ("task_id", 1), ("message_id", 1)],
            name="anime_generated_links_task",
        )
        _GENERATED_LINK_COLLECTION = collection
        return _GENERATED_LINK_COLLECTION
    except Exception as exc:
        print(f"ANIME GENERATED LINK DB INIT ERROR: {exc}", flush=True)
        return None


def _anime_generated_link_store(uid, state, payload):
    _anime_generated_links_store_batch(uid, state, [payload])


def _anime_generated_links_store_batch(uid, state, payloads):
    collection = _anime_generated_link_collection()
    task_id = str(state.get("animeT_task_id") or "")
    if collection is None or not task_id or UpdateOne is None:
        raise RuntimeError("MongoDB generated-link storage is unavailable or missing task/message IDs.")
    operations = []
    for payload in payloads:
        message_id = int((payload or {}).get("message_id") or 0)
        if not message_id:
            raise RuntimeError("Generated-link record is missing a Telegram message ID.")
        operations.append(UpdateOne(
            {"_id": f"{int(uid)}:{task_id}:{message_id}"},
            {"$set": {
                "uid": int(uid),
                "task_id": task_id,
                "message_id": message_id,
                "payload": _bson_safe_state(payload),
                "updated_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        ))
    if operations:
        collection.bulk_write(operations, ordered=False)


def _anime_generated_links_load(uid, state, message_ids):
    collection = _anime_generated_link_collection()
    task_id = str(state.get("animeT_task_id") or "")
    if collection is None or not task_id:
        raise RuntimeError("MongoDB generated-link storage is unavailable.")
    ids = [int(value) for value in message_ids]
    if not ids:
        return {}
    records = collection.find({
        "uid": int(uid), "task_id": task_id, "message_id": {"$in": ids},
    })
    return {
        int(record["message_id"]): record.get("payload") or {}
        for record in records
    }


def _anime_generated_links_clear(uid, state):
    collection = _anime_generated_link_collection()
    task_id = str(state.get("animeT_task_id") or "")
    if collection is None or not task_id:
        return False
    try:
        collection.delete_many({"uid": int(uid), "task_id": task_id})
        return True
    except Exception as exc:
        print(f"ANIME GENERATED LINK CLEAR ERROR uid={uid} task={task_id}: {exc}", flush=True)
        return False


_ANIME_QUEUE_RUNNING = set()
_ANIME_QUEUE_TOTALS = {}
_ANIME_QUEUE_PANEL_IDS = {}

def _anime_queue_prompt(tg, uid, state, message, allow_actions=True, recovery=False):
    if recovery:
        rows = []
        if not state.get("queue_recovery_blocked"):
            rows.append([{"text": "Continue", "callback_data": "animeT:queue:continue"}])
        rows.append([{"text": "Clear Queue", "callback_data": "animeT:queue:clear"}])
    else:
        rows = [[
            {"text": "Start", "callback_data": "animeT:queue:start"},
            {"text": "No Starters", "callback_data": "animeT:queue:no-starters"},
        ]] if allow_actions else []
    markup = {"inline_keyboard": rows}
    state["step"] = "queue_confirm"
    panel_id = int(state.get("queue_control_panel_id") or 0)
    payload = {"chat_id": int(uid), "text": message + "\nUse /cancel to cancel the queue.", "reply_markup": markup}
    if panel_id:
        result = tg("editMessageText", dict(payload, message_id=panel_id))
    else:
        result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or panel_id or 0)
        if mid:
            state["queue_control_panel_id"] = mid
            state["prompt_ids"] = [mid]
            _persist_state(uid, state)
    return result


def _anime_queue_offer_recovery(tg, uid, state, message):
    completed = state.get("queue_task_active") and state.get("step") in {"range_complete", "report_pending"}
    report_mid = _anime_process_message_id(state)
    if state.get("queue_task_active") and report_mid:
        state["queue_control_panel_id"] = report_mid
    state["queue_recovery_pending"] = True
    state["prompt_ids"] = list(state.get("prompt_ids") or [])
    if not _persist_state(uid, state):
        state.pop("queue_recovery_pending", None)
        tg("sendMessage", {
            "chat_id": int(uid),
            "text": "Could not save the /anime recovery choice. The queue and task were left unchanged; check MongoDB.",
        })
        return False
    rows = []
    pending = state.get("pending_send")
    if pending and pending.get("retry_at") is None:
        message = (f"Delivery check\n\nCheck destination {pending['key'].split(':')[0]}. "
                   "Retry only after verifying that the last post is missing. Otherwise keep the task paused for review.")
    if not state.get("queue_recovery_blocked"):
        review = pending and pending.get("retry_at") is None
        rows.append([{"text": "Confirmed Missing · Retry" if review else "Continue",
                      "callback_data": "animeT:queue:missing" if review else "animeT:queue:continue"}])
    rows.append([{"text": "Clear Queue", "callback_data": "animeT:queue:clear"}])
    markup = {"inline_keyboard": rows}
    if completed and report_mid:
        result = tg("editMessageReplyMarkup", {
            "chat_id": uid, "message_id": report_mid, "reply_markup": markup,
        })
        if not result.get("ok") and "message is not modified" not in str(result.get("description", "")).lower():
            state.pop("queue_recovery_pending", None)
            _persist_state(uid, state)
            return False
    elif state.get("queue_task_active"):
        if not _anime_process_panel_edit(tg, uid, state, message, markup):
            state.pop("queue_recovery_pending", None)
            _persist_state(uid, state)
            tg("sendMessage", {
                "chat_id": int(uid),
                "text": "The saved /anime process is waiting for recovery, but its process panel could not be edited. The task was not changed.",
            })
            return False
    else:
        state["queue_control_panel_id"] = int(
            state.get("queue_control_panel_id") or state.get("animeT_queue_panel_id")
            or state.get("animeT_details_message_id") or 0
        )
        result = _anime_queue_prompt(tg, uid, state, message, recovery=True)
        if not result.get("ok"):
            state.pop("queue_recovery_pending", None)
            _persist_state(uid, state)
            return False
    return True

def _next_process_panel(tg, uid, state):
    mid = int(state.get("queue_control_panel_id") or 0)
    if mid and state.get("saved_report"):
        tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": mid,
                                      "reply_markup": {"inline_keyboard": []}})
        return 0
    return mid


def _animeT_starters_prompt(tg, uid, state, notice=None):
    state["step"] = "animeT_starters"
    starters = state.setdefault("animeT_starter_messages", [])
    rows = []
    if starters:
        rows.append([{"text": "Continue to Posts", "callback_data": "animeT:starter:continue"}])
    rows.append([{"text": "No Starters", "callback_data": "animeT:starter:none"}])
    panel_id = int(state.get("animeT_process_message_id") or state.get("animeT_panel_id") or 0)
    payload = {
        "chat_id": int(uid),
        "text": (notice or "Starter messages for this AnimeT process. Send any message type. Save up to 20. Use /cancel to cancel.") + "\n\nSaved: {}/20".format(len(starters)),
        "reply_markup": {"inline_keyboard": rows},
    }
    if panel_id:
        result = tg("editMessageText", dict(payload, message_id=panel_id))
    else:
        result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or panel_id or 0)
        if mid:
            state["animeT_panel_id"] = mid
            state["animeT_process_message_id"] = mid
            state["prompt_ids"] = [mid]
    _persist_state(uid, state)
    return result

def _animeT_starters_finish(tg, uid, state, none=False):
    if none:
        state["animeT_starter_messages"] = []
    state["animeT_starters_configured"] = True
    _persist_state(uid, state)
    if state.get("queue_task_active"):
        state["range_delivery_cursor"] = 0
        state["range_processing"] = True
        state["step"] = "range_processing"
        _persist_state(uid, state)
        _anime_range_delivery_worker(tg, int(uid), state, state.get("range_complete_episodes") or [], False)
        return True
    if state.get("queue_mode") and state.get("animeT_process"):
        panel_id = int(state.get("animeT_panel_id") or 0)
        if panel_id:
            state["anime_posts_panel_id"] = panel_id
        state["step"] = "posts"
        state.setdefault("posts", [])
        _persist_state(uid, state)
        _send_prompt(tg, uid, state, "Send up to 5 Anime posts. Tap Save Process after the last post.", done=True, done_label="Save Process")
        return True
    _anime_queue_save_task(tg, uid, state)
    return True

def _animeT_setup_complete(tg, uid, state):
    """Finish a configured AnimeT draft without re-asking for starters."""
    if state.get("animeT_process") and state.get("queue_mode") and not state.get("queue_task_active"):
        return _anime_queue_save_task(tg, uid, state)
    return _send_round(tg, uid, state)


def _anime_process_identity(state):
    posts = state.get("posts") or []
    raw = ""
    for post in posts:
        raw = str(post.get("text") or post.get("caption") or "")
        if raw.strip():
            break
    raw = unicodedata.normalize("NFKC", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    lines = [re.sub(r"[*_~`]+", "", line).strip() for line in raw.splitlines()]
    lines = [re.sub(r"\s+", " ", line).strip() for line in lines]
    lines = [line for line in lines if line and not re.fullmatch(r"[─━—–_=·.\s]+", line)]
    season = ""
    for line in lines:
        m = re.search(r"\bseason\s*[:#-]?\s*([\w.-]+)", line, re.I)
        if m:
            season = "Season " + m.group(1)
            break
    title = next((line for line in lines if not re.search(
        r"\b(?:season|episode|ep|audio|quality)\s*[:#-]", line, re.I)), "Anime process")
    title = re.sub(r"\s+", " ", title).strip()
    return title[:180], season


def _anime_process_details_text(state, process_number, status="Saved · Waiting"):
    title, season = _anime_process_identity(state)
    qualities = sorted({q for post in (state.get("posts") or []) for button in _buttons(post)
                       if (q := _bulk_detect_quality(button.get("text") or ""))},
                      key=_quality_order)
    count_token = ""
    for post in (state.get("posts") or []):
        for field in ("text", "caption"):
            match = _COUNT_TOKEN_PATTERN.search(str(post.get(field) or ""))
            if match:
                count_token = match.group(0)
                break
        if count_token:
            break
    start, step = _bulk_count_spec(state)
    destinations = state.get("destinations") or []
    lines = [f"Process {process_number} · {status}", f"Name: {title}"]
    if season:
        lines.append(season)
    lines.extend([
        f"Starter messages: {len(state.get('animeT_starter_messages') or [])}",
        f"Template posts: {len(state.get('posts') or [])}",
        "Qualities: " + (", ".join(qualities) if qualities else "Not detected"),
        "Count variable: " + (count_token or "None"),
        f"Starting episode: {start}" if count_token else "Episode numbering: detected link IDs",
        f"Destinations: {len(destinations)}",
    ])
    return "\n".join(lines)


def _anime_process_message_id(state):
    """Return the immutable Telegram panel ID assigned to one queued process."""
    return int(
        (state or {}).get("animeT_process_message_id")
        or (state or {}).get("animeT_details_message_id")
        or (state or {}).get("animeT_status_message_id")
        or (state or {}).get("range_panel_id")
        or (state or {}).get("animeT_panel_id")
        or (state or {}).get("anime_posts_panel_id")
        or 0
    )


def _anime_process_panel_edit(tg, uid, state, text, reply_markup=None):
    message_id = _anime_process_message_id(state)
    if not message_id:
        return False
    result = tg("editMessageText", {
        "chat_id": int(uid),
        "message_id": message_id,
        "text": str(text),
        "reply_markup": reply_markup or {"inline_keyboard": []},
    })
    if not result.get("ok") and "message is not modified" not in str(result.get("description") or "").lower():
        print(f"ANIME PROCESS PANEL EDIT ERROR uid={uid} message_id={message_id}: {result}", flush=True)
        return False
    return True


def _anime_queue_save_task(tg, uid, state):
    uid = int(uid)
    count = _anime_queue_count(uid)
    if count is None:
        tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. This process was not queued; check MongoDB and try again."})
        return True
    if count >= 100:
        _anime_queue_prompt(tg, uid, state, "Maximum 100 Anime processes saved. Tap Start to run them in sequence.")
        return True
    task = copy.deepcopy(state)
    task["queue_mode"] = False
    task.pop("queue_task_active", None)
    task.pop("queue_index", None)
    task["animeT_task_id"] = str(task.get("animeT_task_id") or secrets.token_hex(12))
    state["animeT_task_id"] = task["animeT_task_id"]
    report_mid = _anime_process_message_id(state)
    task["animeT_process_message_id"] = report_mid
    task["animeT_queue_panel_id"] = report_mid
    task["prompt_ids"] = []
    task.pop("destination_prompt_id", None)
    task.pop("bulk_prompt_id", None)
    task["animeT_details_message_id"] = report_mid
    task["animeT_status_message_id"] = report_mid
    task["range_panel_id"] = report_mid
    details = _anime_process_details_text(task, count + 1)
    if not report_mid:
        tg("sendMessage", {"chat_id": uid, "text": "The process panel ID is missing, so this process was not queued. Please restart /anime."})
        return True
    if not _persist_state(uid, state):
        tg("sendMessage", {"chat_id": uid, "text": "Could not save this /anime process identity in MongoDB. The process was not queued; check the database and retry."})
        return True
    if not _anime_queue_append(uid, task):
        tg("sendMessage", {"chat_id": uid, "text": "Queue storage failed. This process was not queued; check MongoDB and retry."})
        return True
    queue_state = {
        "queue_mode": True, "animeT_process": True, "saved_report": True,
        "queue_control_panel_id": report_mid, "animeT_panel_id": report_mid,
        "destinations": copy.deepcopy(state.get("destinations") or []),
        "destination_ids": list(state.get("destination_ids") or []),
        "destination_id": state.get("destination_id"),
    }
    result = _anime_queue_prompt(tg, uid, queue_state, details +
        "\n\nSend the next starter, choose No Starters or tap Start to run the queue.")
    if not result.get("ok"):
        print(f"ANIME QUEUE PROCESS PANEL EDIT ERROR uid={uid} message_id={report_mid}: {result}", flush=True)
        if not _anime_queue_pop(uid, task["animeT_task_id"]):
            tg("sendMessage", {"chat_id": uid, "text": "The process panel could not be edited and MongoDB could not roll back the saved task. Do not retry until the queue is checked."})
        else:
            tg("sendMessage", {"chat_id": uid, "text": "The process panel could not be saved as its report, so this process was not queued. Please retry."})
        return True
    _cleanup_prompt(tg, uid, state)
    _STATES[uid] = queue_state
    _persist_state(uid, queue_state)
    return True


def _pin_confirmed(tg, uid, state, destination_id, message_id):
    """The delivery is durable before a pin can block on Telegram."""
    def checkpoint(deadline):
        if deadline is not None:
            state["pending_pin"] = [destination_id, message_id]
            _persist_state(uid, state)
    with telegram_limits.operation(checkpoint=checkpoint):
        pinned = delivery_pin.first(tg, state, destination_id, message_id)
    if pinned is not None:
        state.pop("pending_pin", None)
        _persist_state(uid, state)
    return pinned


def _animeT_deliver_saved_starters(tg, uid, task):
    starters = list(task.get("animeT_starter_messages") or [])
    destinations = list(task.get("destinations") or [])
    ledger = task.setdefault("animeT_starter_delivery", {})
    errors = []
    for destination in destinations:
        destination_id = int(destination.get("id") or 0)
        for index, starter in enumerate(starters):
            key = f"{destination_id}:{index}"
            if (ledger.get(key) or {}).get("sent"):
                if ledger[key].get("message_id"):
                    task.setdefault("first_delivery_ids", {}).setdefault(str(destination_id), ledger[key]["message_id"])
                continue
            try:
                def deliver():
                    content = starter.get("content")
                    if isinstance(content, dict):
                        return _send_animeT_starter(tg, destination_id, content)
                    return tg("copyMessage", {
                        "chat_id": destination_id,
                        "from_chat_id": int(starter.get("chat_id") or uid),
                        "message_id": int(starter.get("message_id") or 0),
                    })
                sent = _queued_send(tg, uid, task, "starter:" + key, deliver)
                if not isinstance(sent, dict) or not sent.get("ok"):
                    error = str((sent or {}).get("description") or "send failed")
                    errors.append(f"{destination_id}: {error}")
                else:
                    sent_mid = int(((sent.get("result") or {}).get("message_id") or 0))
                    ledger[key] = {"sent": True, "message_id": sent_mid}
                    if not _persist_state(uid, task):
                        return errors + ["Starter delivered. Check the saved progress before retrying."]
                    pinned = _pin_confirmed(tg, uid, task, destination_id, sent_mid)
                    if pinned:
                        ledger[key]["pinned"] = True
                    elif pinned is False:
                        errors.append(f"{destination_id}: first starter delivered but could not be pinned")
                _persist_state(uid, task)
                if task.get("pending_send"):
                    return errors
            except Exception as exc:
                print(f"ANIMET STARTER SEND ERROR uid={uid} destination={destination_id}: {exc}", flush=True)
                errors.append(f"{destination_id}: {exc}")
                if task.get("pending_send"):
                    return errors
    return errors


def _anime_queue_run_next(tg, uid):
    uid = int(uid)
    queue_count = _anime_queue_count(uid)
    if queue_count is None:
        tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. No AnimeT task was started; check MongoDB and retry."})
        _ANIME_QUEUE_RUNNING.discard(uid)
        return
    if not queue_count:
        panel_id = int(_ANIME_QUEUE_PANEL_IDS.pop(int(uid), 0) or 0)
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        _ANIME_QUEUE_TOTALS.pop(int(uid), None)
        _STATES.pop(int(uid), None)
        _anime_queue_clear(uid)
        return
    task = _anime_queue_peek(uid)
    if task is None:
        tg("sendMessage", {"chat_id": uid, "text": "MongoDB could not load the next /anime task. The queue remains saved; check MongoDB and retry."})
        _ANIME_QUEUE_RUNNING.discard(uid)
        return
    saved_state = _get_state(uid)
    if (
        saved_state
        and saved_state.get("queue_task_active")
        and str(saved_state.get("animeT_task_id") or "")
        == str(task.get("animeT_task_id") or "")
    ):
        task = saved_state
    if not _ANIME_QUEUE_PANEL_IDS.get(uid):
        _ANIME_QUEUE_PANEL_IDS[uid] = int(task.get("animeT_queue_panel_id") or 0)
    queue_total = int(_ANIME_QUEUE_TOTALS.get(int(uid), _anime_queue_total(uid, queue_count)))
    process_number = max(1, queue_total - queue_count + 1)
    task["animeT_process_number"] = process_number
    task["animeT_queue_total"] = queue_total
    task["queue_task_active"] = True
    task["queue_mode"] = False
    task["prompt_ids"] = []
    if not _anime_queue_set_status(uid, running=True, active_task_id=task.get("animeT_task_id"), total_count=queue_total):
        tg("sendMessage", {"chat_id": uid, "text": "Could not persist the active /anime process in MongoDB. No task was started; check MongoDB and retry."})
        _ANIME_QUEUE_RUNNING.discard(uid)
        return
    details_mid = _anime_process_message_id(task)
    if details_mid:
        task["animeT_process_message_id"] = details_mid
        task["animeT_panel_id"] = details_mid
        task["anime_posts_panel_id"] = details_mid
        task["range_panel_id"] = details_mid
        task["animeT_status_message_id"] = details_mid
        task["animeT_queue_panel_id"] = details_mid
        _anime_process_panel_edit(
            tg, uid, task,
            _anime_process_details_text(task, process_number, "Starting..."),
        )
    task["step"] = "queue_starting"
    _STATES[int(uid)] = task
    _persist_state(uid, task)
    starter_errors = _animeT_deliver_saved_starters(tg, uid, task)
    if task.get("pending_send"):
        _ANIME_QUEUE_RUNNING.discard(uid)
        _anime_queue_offer_recovery(tg, uid, task, "Check the last starter delivery before continuing.")
        return
    if starter_errors:
        _anime_process_panel_edit(
            tg, uid, task,
            _anime_process_details_text(task, process_number, "Starter delivery warning")
            + "\n\n" + "\n".join(starter_errors)[:2500],
        )
    if task.get("auto_source_chat_id") and task.get("auto_source_first_id") and task.get("auto_source_last_id"):
        _STATES[int(uid)] = task
        task["step"] = "auto_generating"
        _persist_state(uid, task)
        _anime_process_panel_edit(
            tg, uid, task,
            _anime_process_details_text(task, process_number, "Generating and Mapping Links..."),
        )
        threading.Thread(
            target=_anime_auto_range_worker,
            args=(tg, int(uid), task, int(task["auto_source_chat_id"]), int(task["auto_source_first_id"]), int(task["auto_source_last_id"])),
            daemon=True, name=f"animeT-process-links-{int(uid)}",
        ).start()
        return
    _STATES[int(uid)] = task
    _persist_state(uid, task)
    if task.get("mode") == "bulk":
        task["step"] = "bulk_processing"
        if task.get("bulk_no_links"):
            _bulk_process_without_links(tg, uid, task)
        else:
            _bulk_process(tg, uid, task)
    elif task.get("range_complete_episodes"):
        task["range_delivery_cursor"] = 0
        task["range_processing"] = True
        task["step"] = "range_processing"
        _persist_state(uid, task)
        _anime_range_delivery_worker(tg, int(uid), task, task.get("range_complete_episodes"), False)
    else:
        task["step"] = "links"
        _send_round(tg, uid, task)

def _animeT_delete_starters(tg, uid, state):
    for starter in list(state.get('animeT_starter_messages') or []):
        if starter.get("original_deleted"):
            continue
        chat_id = int(starter.get('chat_id') or uid)
        message_id = int(starter.get('message_id') or 0)
        if message_id and _delete(tg, chat_id, message_id):
            starter["original_deleted"] = True
    state['animeT_starter_messages'] = []
    _persist_state(uid, state)


def _animeT_starter_content(message):
    """Build a database-backed payload that can be resent without its DM original."""
    content = copy.deepcopy(message)
    for key in ("message_id", "chat", "from", "date", "edit_date", "forward_origin",
                 "forward_from_chat", "forward_from_message_id", "reply_to_message",
                 "via_bot", "sender_chat"):
        content.pop(key, None)
    supported = (
        "text", "photo", "video", "animation", "document", "audio", "voice",
        "video_note", "sticker", "contact", "location", "venue", "poll", "dice",
    )
    if not any(content.get(key) for key in supported):
        return None
    return content


def _send_animeT_starter(tg, destination, content):
    """Send a saved starter payload using Telegram file IDs/content stored in Mongo."""
    if any(content.get(key) for key in ("text", "photo", "video", "animation", "document",
                                        "audio", "voice", "video_note", "sticker")):
        return _send_post_with_retry(tg, destination, content, 0, 0)
    special_fields = {
        "contact": ("sendContact", ("phone_number", "first_name", "last_name", "vcard")),
        "location": ("sendLocation", ("latitude", "longitude", "horizontal_accuracy", "live_period", "heading", "proximity_alert_radius")),
        "venue": ("sendVenue", ("location", "title", "address", "foursquare_id", "foursquare_type", "google_place_id", "google_place_type")),
        "poll": ("sendPoll", ("question", "options", "is_anonymous", "type", "allows_multiple_answers", "correct_option_id", "explanation", "explanation_entities", "open_period", "close_date")),
        "dice": ("sendDice", ("emoji",)),
    }
    for field, (method, allowed) in special_fields.items():
        if content.get(field):
            payload = {"chat_id": int(destination)}
            value = content[field]
            if isinstance(value, dict):
                payload.update({key: value[key] for key in allowed if key in value})
            else:
                payload[field] = value
            return tg(method, payload)
    return {"ok": False, "description": "Unsupported saved starter message type."}


def _finish_report(tg, uid, state, text):
    """Resume an interrupted report edit without re-entering the send loop."""
    state.update(step="report_pending", pending_report=text)
    if not _persist_state(uid, state) or not _anime_process_panel_edit(tg, uid, state, text):
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        return True
    state.pop("pending_report", None)
    state["step"] = "range_complete"
    if not _persist_state(uid, state):
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        return True
    return _anime_queue_task_finished(tg, uid, state)


def _anime_queue_task_finished(tg, uid, state):
    if not state.get("queue_task_active"):
        return False
    if state.get("step") != "range_complete" and _anime_process_message_id(state):
        text = _anime_process_details_text(state, state.get("animeT_process_number", 1), "✨ Delivery complete")
        return _finish_report(tg, uid, state, text)
    task = _anime_queue_peek(uid)
    if task is None and _anime_queue_count(uid) is None:
        tg("sendMessage", {
            "chat_id": int(uid),
            "text": "The process finished, but MongoDB could not read the /anime queue. Its report is complete; the task remains saved to prevent an unsafe retry.",
        })
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        return True
    task_id = str(state.get("animeT_task_id") or "")
    if task is None or str(task.get("animeT_task_id") or "") != task_id:
        tg("sendMessage", {
            "chat_id": int(uid),
            "text": "The process finished, but the MongoDB queue does not match the active task. Queue advancement stopped to prevent duplicate delivery.",
        })
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        return True
    if not _anime_queue_pop(uid, task_id):
        tg("sendMessage", {
            "chat_id": int(uid),
            "text": "The process finished, but MongoDB could not advance the /anime queue. Its report is complete; the queue remains saved to prevent duplicate delivery.",
        })
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        return True
    _anime_queue_set_status(uid, running=True, active_task_id="")
    _cleanup_prompt(tg, uid, state)
    _animeT_delete_starters(tg, uid, state)
    _delete_saved_state(uid)
    # Start the next process immediately after this process fully completes.
    _anime_queue_run_next(tg, int(uid))
    return True

def _anime_queue_start(tg, uid, state):
    if state.get("queue_recovery_blocked"):
        tg("sendMessage", {
            "chat_id": int(uid),
            "text": "This active /anime task has no recoverable progress snapshot. It was not replayed to avoid duplicate posts; use /cancel to discard the saved queue.",
        })
        return True
    queue_count = _anime_queue_count(uid)
    if queue_count is None:
        tg("sendMessage", {"chat_id": int(uid), "text": "Queue storage is unavailable. No AnimeT task was started; check MongoDB and retry."})
        return True
    head = _anime_queue_peek(uid) if queue_count else None
    if queue_count and head is None:
        tg("sendMessage", {"chat_id": int(uid), "text": "MongoDB could not load the first /anime task. The queue remains saved; check MongoDB and retry."})
        return True
    _ANIME_QUEUE_PANEL_IDS[int(uid)] = int(state.get("queue_control_panel_id") or 0)
    panel_id = _ANIME_QUEUE_PANEL_IDS[int(uid)]
    if not _anime_queue_set_status(uid, running=True, active_task_id="", total_count=queue_count):
        tg("sendMessage", {"chat_id": int(uid), "text": "Could not mark the /anime queue as running in MongoDB. No process was started; check the database and retry."})
        return True
    if panel_id and not state.get("saved_report") and not state.get("queue_recovery_prompt_in_task_panel"):
        _delete(tg, uid, panel_id)
    _cleanup_prompt(tg, uid, state)
    _STATES.pop(int(uid), None)
    _ANIME_QUEUE_RUNNING.add(int(uid))
    _ANIME_QUEUE_TOTALS[int(uid)] = queue_count
    _anime_queue_run_next(tg, int(uid))
    return True


def _anime_queue_recover_active(tg, uid, state):
    queue_count = _anime_queue_count(uid)
    if queue_count is None:
        tg("sendMessage", {"chat_id": int(uid), "text": "Queue storage is unavailable. The active task was not resumed; check MongoDB and retry."})
        return True
    head = _anime_queue_peek(uid) if queue_count else None
    if not state.get("queue_task_active"):
        return False
    task_id = str(state.get("animeT_task_id") or "")
    active_task_id = ""
    collection = _anime_queue_collection()
    if collection is not None:
        try:
            record = collection.find_one({"_id": str(int(uid))}) or {}
            active_task_id = str(record.get("active_task_id") or "")
        except Exception as exc:
            print(f"ANIME QUEUE RECOVERY READ ERROR uid={uid}: {exc}", flush=True)
            tg("sendMessage", {"chat_id": int(uid), "text": "MongoDB could not verify the active /anime task. Recovery stopped to avoid duplicate delivery."})
            return True
    if active_task_id and active_task_id != task_id:
        tg("sendMessage", {"chat_id": int(uid), "text": "The saved /anime queue points to a different active task. Recovery stopped to avoid duplicate delivery."})
        return True
    if not active_task_id and (not head or str(head.get("animeT_task_id") or "") != task_id):
        _delete_saved_state(uid)
        _ANIME_QUEUE_RUNNING.add(int(uid))
        _anime_queue_run_next(tg, int(uid))
        return True
    if not head or str(head.get("animeT_task_id") or "") != task_id:
        tg("sendMessage", {"chat_id": int(uid), "text": "The active /anime task is missing from its MongoDB queue. Recovery stopped to avoid duplicate delivery."})
        return True
    _ANIME_QUEUE_TOTALS[int(uid)] = int(state.get("animeT_queue_total") or _anime_queue_total(uid, queue_count))
    _ANIME_QUEUE_PANEL_IDS[int(uid)] = int(state.get("animeT_queue_control_panel_id") or 0)
    if int(uid) in _ANIME_QUEUE_RUNNING:
        tg("sendMessage", {"chat_id": int(uid), "text": "This /anime process is already running. Its saved queue and delivery progress were kept."})
        return True
    _ANIME_QUEUE_RUNNING.add(int(uid))
    if state.get("pending_pin"):
        destination_id, message_id = state["pending_pin"]
        state.get("first_delivery_ids", {}).pop(str(destination_id), None)
        _pin_confirmed(tg, uid, state, destination_id, message_id)
    step = str(state.get("step") or "")
    if step in {"range_incomplete", "range_ready", "range_skip_confirm", "auto_error"}:
        if step == "auto_error" and state.get("mt_reconnect"):
            _ANIME_QUEUE_RUNNING.discard(int(uid))
            return _reconnect_prompt(tg, uid, state)
        if step == "auto_error":
            issue = (
                "Automatic link generation stopped before mapping completed: "
                + str(state.get("auto_error") or "unknown error")[:300]
            )
            issues = state.setdefault("range_scan_issues", [])
            if issue not in issues:
                issues.append(issue)
            state["range_manual_mode"] = False
            state["step"] = "range_incomplete"
        if step == "range_skip_confirm":
            state["step"] = "range_incomplete"
        _persist_state(uid, state)
        _anime_range_panel(
            tg,
            int(uid),
            state,
            "Recovered this /anime process from its saved MongoDB checkpoint. Its link mappings and delivery position were preserved; continue adding links or confirm a skip.",
        )
        return True
    if step == "report_pending":
        _finish_report(tg, uid, state, state["pending_report"])
        return True
    if step == "range_complete":
        _anime_queue_task_finished(tg, int(uid), state)
        return True
    if step == "queue_starting":
        _anime_queue_run_next(tg, int(uid))
        return True
    if step == "auto_generating":
        required = ("auto_source_chat_id", "auto_source_first_id", "auto_source_last_id")
        if not all(state.get(key) for key in required):
            _ANIME_QUEUE_RUNNING.discard(int(uid))
            tg("sendMessage", {"chat_id": int(uid), "text": "The saved AnimeT source range is incomplete. Its queue remains saved; correct the source selection before retrying."})
            return True
        args = (
            tg, int(uid), state, int(state["auto_source_chat_id"]),
            int(state["auto_source_first_id"]), int(state["auto_source_last_id"]),
        )
        worker = _anime_auto_range_worker
    elif step == "links_range_scanning" and state.get("range_rescanning"):
        args = (tg, int(uid), state, int(state["bulk_range_first_id"]), int(state["bulk_range_last_id"]),
                int(state["bulk_source_chat_id"]), state.get("range_exact_source_ids"), None)
        worker = _anime_links_range_worker
    elif step == "links_range_scanning" and (
        state.get("auto_link_payloads") or state.get("range_exact_source_ids")
    ):
        args = (
            tg, int(uid), state, int(state["auto_link_source_chat"]),
            int(state["auto_link_first_id"]), int(state["auto_link_last_id"]),
        )
        worker = lambda *worker_args: _anime_links_range_worker(
            *worker_args,
            exact_ids=state.get("auto_link_exact_ids") or state.get("range_exact_source_ids"),
            direct_messages=True if state.get("range_exact_source_ids") else state.get("auto_link_payloads"),
        )
    elif step == "range_processing" or (step == "paused_delivery" and state.get("range_complete_episodes")):
        args = (tg, int(uid), state, state.get("range_complete_episodes") or [], True)
        worker = _anime_range_delivery_worker
    elif step in {"bulk_processing", "bulk_paused"}:
        state["step"] = "bulk_processing"
        args = (tg, int(uid), state)
        worker = (
            _bulk_process_without_links
            if state.get("bulk_no_links")
            else _bulk_process
        )
    elif step in {"links", "paused_delivery"}:
        state["step"] = "links"
        _send_round(tg, int(uid), state)
        return True
    else:
        _ANIME_QUEUE_RUNNING.discard(int(uid))
        tg("sendMessage", {"chat_id": int(uid), "text": "The saved /anime task is not in a resumable processing step. Its queue remains saved; use /cancel only if you intend to discard it."})
        return True
    threading.Thread(
        target=worker, args=args, daemon=True,
        name=f"animeT-recovery-{int(uid)}",
    ).start()
    return True


def recover_queued_tasks(tg, is_admin, admin_ids):
    """Offer one explicit Continue/Clear choice for each saved queue at startup."""
    collection = _anime_queue_collection()
    if collection is None:
        return
    for uid in sorted({int(value) for value in admin_ids if int(value) > 0}):
        if not is_admin(uid) or uid in _ANIME_QUEUE_RUNNING:
            continue
        try:
            record = collection.find_one({"_id": str(uid)}) or {}
        except Exception as exc:
            print(f"ANIME QUEUE STARTUP RECOVERY READ ERROR uid={uid}: {exc}", flush=True)
            continue
        queue_count = _anime_queue_count(uid)
        if queue_count is None:
            print(f"ANIME QUEUE STARTUP RECOVERY UNAVAILABLE uid={uid}", flush=True)
            continue
        if not queue_count:
            continue
        head = _anime_queue_peek(uid) if queue_count else None
        if head is None:
            print(f"ANIME QUEUE STARTUP RECOVERY HEAD MISSING uid={uid}", flush=True)
            continue
        _ANIME_QUEUE_TOTALS[uid] = int(record.get("total_count") or record.get("task_count") or queue_count)
        state = _get_state(uid)
        if state and state.get("queue_recovery_pending"):
            continue
        active_task_id = str(record.get("active_task_id") or "")
        head_task_id = str(head.get("animeT_task_id") or "")
        if active_task_id and active_task_id != head_task_id:
            print(f"ANIME QUEUE STARTUP RECOVERY MISMATCH uid={uid}", flush=True)
            continue
        if state and state.get("queue_task_active"):
            if str(state.get("animeT_task_id") or "") != head_task_id:
                print(f"ANIME QUEUE STARTUP SESSION MISMATCH uid={uid}", flush=True)
                continue
            _ANIME_QUEUE_PANEL_IDS[uid] = int(state.get("animeT_queue_control_panel_id") or 0)
            _anime_queue_offer_recovery(
                tg,
                uid,
                state,
                "A saved /anime process was interrupted. Its MongoDB checkpoint is preserved. Choose Continue to resume it or Clear Queue to discard all saved processes.",
            )
            continue
        report_mid = _anime_process_message_id(head)
        recovery_panel_id = 0 if active_task_id else report_mid
        recovery_state = {
            "step": "queue_confirm",
            "queue_mode": True,
            "animeT_process": True,
            "queue_recovery_blocked": bool(active_task_id),
            "queue_recovery_prompt_in_task_panel": bool(recovery_panel_id),
            "queue_control_panel_id": recovery_panel_id,
            "animeT_panel_id": recovery_panel_id,
            "anime_posts_panel_id": recovery_panel_id,
            "animeT_details_message_id": recovery_panel_id,
            "animeT_status_message_id": recovery_panel_id,
            "prompt_ids": [recovery_panel_id] if recovery_panel_id else [],
            "destinations": copy.deepcopy(head.get("destinations") or []),
            "destination_ids": list(head.get("destination_ids") or []),
            "destination_id": head.get("destination_id"),
        }
        _STATES[uid] = recovery_state
        message = (
            "An active /anime task has no recoverable progress snapshot. "
            "Continue cannot safely replay it; choose Clear Queue only if you intend to discard all saved tasks."
            if active_task_id
            else "Recovered {} saved /anime processes in their original order. Choose Continue to resume the queue or Clear Queue to discard it.".format(queue_count)
        )
        _anime_queue_offer_recovery(tg, uid, recovery_state, message)

def _get_state(uid):
    state = _STATES.get(int(uid))
    if state is not None:
        return state
    collection = _session_collection()
    if collection is None:
        return None
    try:
        record = collection.find_one({"_id": str(int(uid))})
        state = _restore_session_state((record or {}).get("state"))
        if isinstance(state, dict):
            _STATES[int(uid)] = state
            return state
    except Exception as exc:
        print(f"ANIME SESSION LOAD ERROR uid={uid}: {exc}", flush=True)
    return None


def _delete(tg, chat_id, mid):
    try:
        if chat_id and mid:
            result = tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(mid)})
            if result.get("ok"):
                return True
            description = str(result.get("description") or "").lower()
            if "message to delete not found" in description or "message_id_invalid" in description:
                return True
            print(f"ANIME DELETE ERROR chat={chat_id} message={mid}: {result}", flush=True)
            return False
    except Exception as exc:
        print(f"ANIME DELETE ERROR chat={chat_id} message={mid}: {exc}", flush=True)
        return False
    return True


def _cleanup_prompt(tg, uid, state, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    persistent_animeT_panel = (
        int(state.get("animeT_panel_id") or state.get("anime_posts_panel_id") or 0)
        if state.get("animeT_process") or state.get("queue_task_active")
        else 0
    )
    for mid in list(state.get("prompt_ids") or []):
        if persistent_animeT_panel and int(mid or 0) == persistent_animeT_panel:
            continue
        _delete(tg, uid, mid)
    state["prompt_ids"] = [persistent_animeT_panel] if persistent_animeT_panel else []
    if not persistent_animeT_panel:
        state.pop("anime_posts_panel_id", None)
    state.pop("destination_prompt_id", None)


_SETUP_PARENTS = {
    "posts": "animeT_starters", "quality_start": "posts",
    "quality_mode": "quality_start", "quality_final": "quality_mode",
    "auto_source_last": "auto_source_first",
}


def _setup_parent(state):
    step = state.get("step")
    if step == "auto_source_first":
        if state.get("quality_mode") == "multiple":
            return "quality_final"
        if state.get("quality_mode") == "batch":
            return "quality_shift" if state.get("quality_start") != 3 else "quality_mode"
        return "posts"
    if step == "posts" and not state.get("animeT_process"):
        return None
    return _SETUP_PARENTS.get(step)


def _back_row(step):
    return [{"text": "Back", "callback_data": "anime:back:" + step}]


def _quality_page(tg, uid, state, text, rows):
    rows.append(_back_row(state["step"]))
    payload = {"chat_id": int(uid), "text": text, "reply_markup": {"inline_keyboard": rows}}
    mid = _anime_process_message_id(state)
    if mid:
        return tg("editMessageText", dict(payload, message_id=mid))
    result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = (result.get("result") or {}).get("message_id")
        if mid:
            state.setdefault("prompt_ids", []).append(mid)
    return result


def _send_quality_prompt(tg, uid, state):
    return _quality_page(tg, uid, state,
        "Starting Quality\n\nChoose the first resolution for the saved posts. The highest available quality is 4K.",
        [[{"text": name, "callback_data": f"anime:quality:{i}"}]
         for i, name in enumerate(("480p", "720p", "1080p", "4K"))])


def _send_quality_mode_prompt(tg, uid, state):
    return _quality_page(tg, uid, state,
        "Quality Mode\n\nBatch sends all episodes at one quality before moving to the next. "
        "Multiple Qualities sends every selected quality for each episode.",
        [[{"text": "Batch", "callback_data": "anime:quality_mode:batch"}],
         [{"text": "Multiple Qualities", "callback_data": "anime:quality_mode:multiple"}]])


def _send_quality_final_prompt(tg, uid, state):
    start = max(0, min(3, int(state.get("quality_start") or 0)))
    labels = ("480p", "720p", "1080p", "4K UHD")
    return _quality_page(tg, uid, state,
        "Final Quality\n\nChoose the highest resolution to include for each episode, starting at " + labels[start] + ".",
        [[{"text": labels[i], "callback_data": f"anime:quality_final:{i}"}] for i in range(start, 4)])


def _setup_back(tg, uid, state):
    parent = _setup_parent(state)
    if not parent or state.get("queue_task_active") or state.get("queue_recovery_pending"):
        return
    draft = dict(state, step=parent)
    if parent in {"posts", "animeT_starters", "quality_start"}:
        for key in ("quality_mode", "quality_start", "quality_final", "quality_count", "quality_shift"):
            draft.pop(key, None)
    if parent == "animeT_starters":
        draft["animeT_starters_configured"] = False
        result = _animeT_starters_prompt(tg, uid, draft)
    elif parent == "posts":
        count = len(draft.get("posts", []))
        result = _send_prompt(tg, uid, draft, f"{count} posts saved. Add another post or tap Save Process to continue.",
                              done=True, done_label="Save Process")
    elif parent == "auto_source_first":
        state.pop("auto_source_first_id", None)
        state.pop("auto_source_chat_id", None)
        return _anime_auto_prompt_range(tg, uid, state)
    elif parent == "quality_shift":
        result = _send_prompt(tg, uid, draft, "Enter the number of posts to send at each quality before switching.")
    else:
        result = {"quality_start": _send_quality_prompt, "quality_mode": _send_quality_mode_prompt,
                  "quality_final": _send_quality_final_prompt}[parent](tg, uid, draft)
    if result and result.get("ok"):
        state.clear()
        state.update(draft)
        _persist_state(uid, state)


def _send_prompt(tg, uid, state, text, done=False, done_cancel=True, done_label="Done"):
    payload = {"chat_id": int(uid), "text": "<i>" + html.escape(str(text or "")) + "</i>", "parse_mode": "HTML"}
    if done:
        rows = []
        if state.get("posts"):
            rows.append([{"text": str(done_label), "callback_data": "anime:done"}])
            if done_cancel:
                rows.append([{"text": "Cancel", "callback_data": "anime:cancel"}])
        if state.get("step") == "posts" and _setup_parent(state):
            rows.append(_back_row("posts"))
        payload["reply_markup"] = {"inline_keyboard": rows}
    else:
        payload["reply_markup"] = {"inline_keyboard": []}
    panel_id = int((state.get("anime_posts_panel_id") or state.get("animeT_panel_id") or 0)) if state.get("step") == "posts" else 0
    if panel_id:
        payload["message_id"] = panel_id
        result = tg("editMessageText", payload)
        description = str(result.get("description") or "").lower()
        if not result.get("ok") and "message is not modified" in description:
            return result
    else:
        result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or panel_id or 0)
        if mid and state.get("step") == "posts":
            state["anime_posts_panel_id"] = mid
            state["animeT_panel_id"] = mid
            state["animeT_process_message_id"] = mid
            if not panel_id or mid != panel_id:
                _persist_state(uid, state)
        if mid and mid not in state.setdefault("prompt_ids", []):
            state["prompt_ids"].append(mid)
    else:
        print(f"ANIME PROMPT ERROR uid={uid}: {result}", flush=True)
    return result


def _destination_keyboard(state):
    return _destination_picker.keyboard(state)


def _show_destination_picker(tg, uid, state, notice=None, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    result = _destination_picker.show(
        tg, uid, state, notice,
        destinations=state.get("destinations") or [],
        prompt_id_key="destination_prompt_id",
        tracked_ids_key="prompt_ids",
    )
    _persist_state(uid, state)
    return result


def _forward_source(msg):
    origin = msg.get("forward_origin") or {}
    if origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        return int(chat.get("id") or 0), int(origin.get("message_id") or 0)
    if origin.get("type") == "chat":
        chat = origin.get("sender_chat") or {}
        return int(chat.get("id") or 0), int(origin.get("message_id") or 0)
    chat = msg.get("forward_from_chat") or {}
    try:
        return int(chat.get("id") or 0), int(msg.get("forward_from_message_id") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _bot_is_admin(tg, chat_id):
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not me.get("ok") or not bot_id:
        return False, "Telegram could not verify the bot account."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this chat.")
    status = str((member.get("result") or {}).get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in both source and destination chats."
    return True, ""


def _validate_target(tg, chat_id, bot_id=None):
    """Validate a shared destination with one getChat and one membership lookup."""
    info = tg("getChat", {"chat_id": int(chat_id)})
    if not info.get("ok"):
        return False, str(info.get("description") or "Telegram could not access the selected destination."), {}, bot_id
    chat = info.get("result") or {}
    if str(chat.get("type") or "") not in {"channel", "group", "supergroup"}:
        return False, "Destination must be a channel or group where the bot can be an administrator.", chat, bot_id

    if not bot_id:
        me = tg("getMe", {})
        bot_id = int(((me.get("result") or {}).get("id") or 0))
        if not me.get("ok") or not bot_id:
            return False, "Telegram could not verify the bot account.", chat, bot_id

    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": int(bot_id)})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this destination."), chat, bot_id
    member_data = member.get("result") or {}
    status = str(member_data.get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in the destination chat.", chat, bot_id
    if status != "creator" and member_data.get("can_post_messages") is False:
        return False, "Bot needs Post Messages permission in the destination channel.", chat, bot_id
    return True, "", chat, bot_id


def _preserve_saved_button_labels(post):
    """Keep source post button labels exactly as saved, bypassing UI Small Caps."""
    markup = post.get("reply_markup")
    if not isinstance(markup, dict):
        return post
    rows = markup.get("inline_keyboard")
    if not isinstance(rows, list):
        return post
    for row in rows:
        for button in row or []:
            if isinstance(button, dict) and button.get("text") is not None:
                button["_preserve_button_content"] = True
    return post

def _buttons(msg):
    markup = msg.get("reply_markup") or {}
    keyboard = markup.get("inline_keyboard") or []
    result = []
    for ri, row in enumerate(keyboard):
        for bi, button in enumerate(row or []):
            if not isinstance(button, dict):
                continue
            label = str(button.get("text") or "Button")
            old_url = str(button.get("url") or "")
            # Every existing inline button gets a new URL, including callback
            # buttons; the task deliberately replaces old button actions with links.
            result.append({"row": ri, "index": bi, "text": label, "old_url": old_url})
    return result


def _small_caps_label(value):
    small = {
        "a":"ᴀ","b":"ʙ","c":"ᴄ","d":"ᴅ","e":"ᴇ","f":"ғ","g":"ɢ",
        "h":"ʜ","i":"ɪ","j":"ᴊ","k":"ᴋ","l":"ʟ","m":"ᴍ","n":"ɴ",
        "o":"ᴏ","p":"ᴘ","q":"ǫ","r":"ʀ","s":"ꜱ","t":"ᴛ","u":"ᴜ",
        "v":"ᴠ","w":"ᴡ","x":"ˣ","y":"ʏ","z":"ᴢ",
    }
    table = str.maketrans({**small, **{key.upper(): val for key, val in small.items()}})
    return re.sub(r"[A-Za-z]+", lambda match: match.group(0).translate(table), str(value or ""))


def _set_button_url(post, button_ref, url):
    markup = copy.deepcopy(post.get("reply_markup") or {})
    rows = markup.get("inline_keyboard") or []
    row = int(button_ref["row"])
    idx = int(button_ref["index"])
    if row >= len(rows) or idx >= len(rows[row]):
        return False
    # Replace the action with a URL while preserving visual button options
    # such as Telegram's button colour and custom-emoji icon.
    button = dict(rows[row][idx] or {})
    for action_key in (
        "callback_data", "web_app", "login_url", "switch_inline_query",
        "switch_inline_query_current_chat", "switch_inline_query_chosen_chat",
        "copy_text", "callback_game", "pay", "request_users", "request_chat",
    ):
        button.pop(action_key, None)
    button["text"] = str(button_ref.get("text") or "Button")
    # This is user-authored content, not a bot navigation label. tg() consumes
    # the private marker before calling Telegram and skips Small Caps conversion.
    button["_preserve_button_content"] = True
    button["url"] = url
    rows[row][idx] = button
    post["reply_markup"] = {"inline_keyboard": rows}
    return True


def _normalise_link_url(value):
    """Normalize common pasted URL forms while preserving query strings and fragments."""
    return _bulk_normalize_url(value)


def _valid_url(value):
    value = _normalise_link_url(value)
    if not value or len(value) > 2048 or re.search(r"[\s<>]", value):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() == "tg":
            return parsed.netloc.lower() in {"resolve", "join", "addstickers", "addemoji", "user"} and bool(parsed.path or parsed.query)
        if parsed.scheme.lower() not in {"http", "https"}:
            return False
        host = parsed.hostname or ""
        return bool(host and "." in host and not host.startswith(".") and not host.endswith("."))
    except (TypeError, ValueError):
        return False


_COUNT_TOKEN_PATTERN = re.compile(r"\{\s*(full\s*)?(\d+)?\s*count(?:\s*[xX]\s*(\d+))?\s*\}", re.I)


def _count_start(posts):
    """Validate count tokens and return the first message ordinal."""
    for post in posts or []:
        for field in ("text", "caption"):
            if _COUNT_TOKEN_PATTERN.search(str(post.get(field) or "")):
                return 1, ""
    return 1, ""


def _count_token_value(match, ordinal):
    """Use the same start, padding, and multiplier rules as the main post builder."""
    full = bool(match.group(1))
    token = match.group(2)
    multiplier = int(match.group(3) or 1)
    ordinal = max(1, int(ordinal or 1))
    if token is None:
        start, width = multiplier, 0
    elif token == "0":
        start, width = 1, 2
    else:
        start = max(1, int(token))
        width = len(token) if token.startswith("0") else 0
    number = start + (ordinal - 1) * multiplier
    rendered = f"{number:0{width}d}" if width else str(number)
    return "𝐄ᴘɪsᴏᴅᴇ: " + rendered if full else rendered


def _replace_count(text, value):
    text = str(text or "")
    return _COUNT_TOKEN_PATTERN.sub(lambda match: _count_token_value(match, value), text)


def _replace_count_entities(text, entities, value, quality_stage=0):
    """Replace all count/quality tokens while keeping Telegram UTF-16 entities aligned."""
    original = str(text or "")
    pattern = re.compile(
        r"\{\s*(?:(?P<full>full)\s*)?(?:(?P<start>\d+)\s*)?count"
        r"(?:\s*[xX]\s*(?P<multiplier>\d+))?\s*\}"
        r"|\{\s*(?P<qfull>full\s*)?quality(?P<detail>d)?\s*\}",
        re.I,
    )
    matches = list(pattern.finditer(original))
    if not matches:
        return original, copy.deepcopy(entities or [])

    def token_value(match):
        if "quality" in match.group(0).lower():
            stage = min(3, max(0, int(quality_stage)))
            plain = ("480p", "720p", "1080p", "4K")[stage]
            detailed = ("480p [SD]", "720p [HD]", "1080p [FHD]", "4K [UHD]")[stage]
            quality = detailed if match.group("detail") else plain
            return "𝐐ᴜᴀʟɪᴛʏ: " + quality if match.group("qfull") else quality
        # Use the same start, zero-padding and multiplier rules as /change.
        token = match.group("start")
        multiplier = int(match.group("multiplier") or 1)
        ordinal = max(1, int(value or 1))
        if token is None:
            number, width = ordinal * multiplier, 0
        elif token == "0":
            number, width = 1 + (ordinal - 1) * multiplier, 2
        else:
            number = max(1, int(token)) + (ordinal - 1) * multiplier
            width = len(token) if token.startswith("0") else 0
        rendered = f"{number:0{width}d}" if width else str(number)
        return "𝐄ᴘɪsᴏᴅᴇ: " + rendered if match.group("full") else rendered

    rendered_parts, cursor = [], 0
    for match in matches:
        rendered_parts.extend((original[cursor:match.start()], token_value(match)))
        cursor = match.end()
    rendered_parts.append(original[cursor:])
    rendered = "".join(rendered_parts)

    def utf16_len(value):
        return len(str(value).encode("utf-16-le")) // 2

    changes = []
    for match in matches:
        replacement = token_value(match)
        changes.append((
            utf16_len(original[:match.start()]),
            utf16_len(original[:match.end()]),
            utf16_len(replacement) - utf16_len(match.group(0)),
        ))

    def map_offset(offset, is_end=False):
        delta = 0
        for start, end, change in changes:
            if offset < start:
                break
            if offset >= end:
                delta += change
                continue
            return start + delta + (change if is_end else 0)
        return offset + delta

    adjusted = []
    for entity in copy.deepcopy(entities or []):
        try:
            start = int(entity.get("offset", 0))
            end = start + int(entity.get("length", 0))
            new_start = map_offset(start, False)
            new_end = map_offset(end, True)
            entity["offset"] = max(0, new_start)
            entity["length"] = max(0, new_end - new_start)
        except (AttributeError, TypeError, ValueError):
            pass
        adjusted.append(entity)
    return rendered, adjusted


def _send_post(tg, destination, post, count_value, quality_stage=0):
    post = copy.deepcopy(post)
    text, text_entities = _replace_count_entities(post.get("text") or "", post.get("entities") or [], count_value, quality_stage)
    caption, caption_entities = _replace_count_entities(post.get("caption") or "", post.get("caption_entities") or [], count_value, quality_stage)
    reply_markup = post.get("reply_markup")

    # Text posts are sent in one API call. Do not copy then edit the copied
    # channel/group message: Telegram can reject that second mutation even
    # when the bot has destination admin rights.
    if "text" in post and post.get("text") is not None and text.strip():
        payload = {"chat_id": int(destination), "text": text}
        if text_entities:
            payload["entities"] = text_entities
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return tg("sendMessage", payload)

    # Media uses Telegram file_id values saved in the session database.

    # Fallback: reuse Telegram's file_id without downloading or transcoding.
    media_fields = [
        ("photo", "sendPhoto"), ("video", "sendVideo"), ("animation", "sendAnimation"),
        ("document", "sendDocument"), ("audio", "sendAudio"), ("voice", "sendVoice"),
        ("video_note", "sendVideoNote"), ("sticker", "sendSticker"),
    ]
    for field, method in media_fields:
        items = post.get(field)
        if not items:
            continue
        item = items[-1] if isinstance(items, list) else items
        if not isinstance(item, dict) or not item.get("file_id"):
            continue
        payload = {"chat_id": int(destination), field: str(item["file_id"])}
        if field not in {"sticker", "video_note"} and caption:
            if post.get("show_caption_above_media") and field in {"photo", "video", "animation"}:
                payload["show_caption_above_media"] = True
            payload["caption"] = caption[:1024]
            if caption_entities:
                payload["caption_entities"] = caption_entities
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return tg(method, payload)
    return {"ok": False, "description": "Unsupported post type or media file_id unavailable."}

def _wait_destination_send_slot(destination):
    """An active Telegram deadline is the only reason to delay a ready post."""
    telegram_limits.gate.wait("bot")


def _queued_send(tg, uid, state, key, action):
    """Persist the exact operation, distinguish a 429 from an unknown outcome."""
    if not state or not state.get("queue_task_active") or not state.get("animeT_task_id"):
        return action()
    pending = state.get("pending_send")
    if pending and (pending["key"] != key or pending.get("retry_at") is None):
        return {"ok": False, "description": "Delivery unverified. Check the destination before retrying."}

    def checkpoint(deadline):
        state["pending_send"] = {"key": key, "retry_at": deadline}
        if not _persist_state(uid, state):
            raise RuntimeError("Could not save the pending delivery. Check storage before continuing.")

    with telegram_limits.operation(check=getattr(tg, "check_worker", None), checkpoint=checkpoint):
        telegram_limits.gate.wait("bot", until=(pending or {}).get("retry_at"))
        checkpoint(None)
        result = telegram_limits.retry(action)
        telegram_limits.check_pending()
    if not isinstance(result, dict):
        return {"ok": False, "description": "Unverified delivery. Check the destination."}
    if (result.get("ok") and (result.get("result") or {}).get("message_id")) or (
            not result.get("ok") and 400 <= int(result.get("error_code") or 0) < 500):
        # The caller saves the successful message ID and clears this marker in one write.
        state.pop("pending_send", None)
    elif result.get("ok"):
        return {"ok": False, "description": "No message ID returned. Check the destination."}
    return result


def _send_destinations_in_order(tg, destinations, post, count_value, quality_stage=0, *,
                                uid=None, state=None, part=""):
    """Yield one receipt at a time. The caller must commit it before the next send."""
    for destination in destinations:
        destination_id = int(destination.get("id") or destination.get("chat_id") or 0)
        result = _queued_send(tg, uid, state, f"{destination_id}:{part}:{count_value}:{quality_stage}",
                              lambda: _send_post_with_retry(tg, destination_id, post, count_value, quality_stage))
        if not isinstance(result, dict) or (result.get("ok") and not (result.get("result") or {}).get("message_id")):
            result = {"ok": False, "description": "Delivery is unverified. Check the destination before retrying."}
        yield destination, destination_id, result
        if not result.get("ok"):
            return


def _send_post_with_retry(tg, destination, post, count_value, quality_stage=0):
    """Retry explicit flood-control rejections only, never ambiguous sends."""
    _wait_destination_send_slot(destination)
    try:
        result = telegram_limits.retry(lambda: _send_post(tg, destination, post, count_value, quality_stage))
    except telegram_limits.OperationCancelled:
        raise
    except Exception as exc:
        return {"ok": False, "description": f"{type(exc).__name__}: {exc}"}
    return result if isinstance(result, dict) else {"ok": False, "description": "Telegram returned an invalid response."}


def _send_multiple_qualities_round(tg, uid, state):
    """Deliver every selected quality for one episode before advancing its count."""
    posts = state["posts"]
    destinations = list(state.get("destinations") or [])
    if not destinations:
        destinations = [{"id": int(state.get("destination_id") or 0), "title": str(state.get("destination_id") or "Unknown")}]

    post_counts = state.get("post_counts")
    if not isinstance(post_counts, list) or len(post_counts) != len(posts):
        legacy_count = max(0, int(state.get("count") or 0))
        post_counts = [legacy_count] * len(posts)
    else:
        post_counts = [max(0, int(value or 0)) for value in post_counts]

    start_stage = max(0, min(3, int(state.get("quality_start") or 0)))
    final_stage = max(start_stage, min(3, int(state.get("quality_final", 3))))
    stages = list(range(start_stage, final_stage + 1))
    round_number = int(state.get("count") or 0) + 1
    delivered = state.setdefault("round_deliveries", {})
    report = []
    delivery_failed = False

    # Save each receipt before advancing to another destination or quality.
    for post_index, post in enumerate(posts):
        count_value = post_counts[post_index] + 1
        for stage in stages:
            pending = [
                destination for destination in destinations
                if not delivered.get(
                    f"{int(destination.get('id') or destination.get('chat_id') or 0)}:{post_index}:{stage}"
                )
            ]
            results = _send_destinations_in_order(tg, pending, post, count_value, stage, uid=uid, state=state, part=post_index)
            stage_failed = False
            for destination, destination_id, result in results:
                delivery_key = f"{destination_id}:{post_index}:{stage}"
                if not result.get("ok"):
                    delivery_failed = True
                    stage_failed = True
                    state["step"] = "paused_delivery"
                    state["delivery_error"] = (
                        f"Episode/Post {post_index + 1}, quality {('480p', '720p', '1080p', '4K')[stage]}, "
                        f"destination {destination.get('title') or destination_id}: "
                        + str(result.get("description") or "Telegram rejected the post")[:300]
                    )
                    state["delivery_progress"] = {
                        "round": round_number, "post_index": post_index,
                        "quality_stage": stage, "destination_id": destination_id,
                    }
                    _persist_state(uid, state)
                    continue
                message_id = int(((result.get("result") or {}).get("message_id") or 0))
                delivered[delivery_key] = {
                    "message_id": message_id, "destination_id": destination_id,
                    "post_index": post_index, "quality_stage": stage,
                }
                if not _persist_state(uid, state):
                    delivery_failed = True
                    stage_failed = True
                    state["step"] = "paused_delivery"
                    state["delivery_error"] = (
                        f"Post {post_index + 1} delivered, but progress save failed. "
                        "Process paused to prevent accidental duplicate delivery."
                    )
                    _persist_state(uid, state)
                    break
                _pin_confirmed(tg, uid, state, destination_id, message_id)
                report.append(
                    f"{destination.get('title') or destination_id} · Post {post_index + 1} · "
                    f"{('480p', '720p', '1080p', '4K')[stage]}: sent"
                )
            if stage_failed:
                break
        if delivery_failed:
            break

    if delivery_failed:
        if state.get("range_processing"):
            state["range_processing"] = False
            state["step"] = "paused_delivery"
            _persist_state(uid, state)
            panel_id = int(state.get("range_panel_id") or 0)
            payload = {"chat_id": uid, "text": "Anime delivery paused.\\n\\n" +
                str(state.get("delivery_error") or "Telegram delivery failed.") +
                "\\n\\nRetry will resume from the saved range cursor.",
                "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:range_retry"}],
                                                    [{"text": "Cancel", "callback_data": "anime:cancel"}]]}}
            if panel_id:
                payload["message_id"] = panel_id
                tg("editMessageText", payload)
            else:
                result = tg("sendMessage", payload)
                if result.get("ok"):
                    state["range_panel_id"] = int((result.get("result") or {}).get("message_id") or 0)
            _persist_state(uid, state)
        else:
            tg("sendMessage", {
                "chat_id": uid,
                "text": "⏸ Anime delivery paused.\\n\\n" + str(state.get("delivery_error") or "Telegram delivery failed.") +
                "\\n\\nRetry will skip qualities already delivered and resume from the same episode and count.",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Retry", "callback_data": "anime:retry"}],
                    [{"text": "Cancel", "callback_data": "anime:cancel"}],
                ]},
            })
        return

    # Count advances only after every selected quality of every post reached every destination.
    completed_deliveries = copy.deepcopy(delivered)
    previous_counts = list(post_counts)
    previous_count = int(state.get("count") or 0)
    post_counts = [value + 1 for value in post_counts]
    state["post_counts"] = post_counts
    state["count"] = max(post_counts or [round_number])
    state["quality_count"] = 0
    state["post_quality_counts"] = [0] * len(posts)
    state["round_deliveries"] = {}
    state.pop("delivery_error", None)
    state.pop("delivery_progress", None)
    if state.get("range_processing"):
        # Persist next range cursor with round counters and cleared per-round ledger.
        state["range_delivery_cursor"] = max(0, int(state.get("range_delivery_cursor") or 0)) + 1
        state["step"] = "range_processing"
        if not _persist_state(uid, state):
            state["post_counts"] = previous_counts
            state["count"] = previous_count
            state["round_deliveries"] = completed_deliveries
            state["range_delivery_cursor"] = max(0, int(state.get("range_delivery_cursor") or 1)) - 1
            state["step"] = "paused_delivery"
            state["range_processing"] = False
            state["delivery_error"] = "Delivered quality stages, but the round commit failed. Retry will resume from the saved ledger."
            _persist_state(uid, state)
            panel_id = int(state.get("range_panel_id") or 0)
            payload = {"chat_id": uid, "text": "Anime delivery paused.\\n\\n" + state["delivery_error"],
                "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:range_retry"}],
                                                    [{"text": "Cancel", "callback_data": "anime:cancel"}]]}}
            if panel_id:
                payload["message_id"] = panel_id
                tg("editMessageText", payload)
            else:
                result = tg("sendMessage", payload)
                if result.get("ok"):
                    state["range_panel_id"] = int((result.get("result") or {}).get("message_id") or 0)
            return
        return

    if state.get("queue_task_active") and _anime_queue_task_finished(tg, uid, state):
        return

    if not _persist_state(uid, state):
        # Restore the last persisted delivery ledger. Retry will skip every
        # successful quality and only commit the counter once MongoDB recovers.
        state["post_counts"] = previous_counts
        state["count"] = previous_count
        state["quality_count"] = int(state.get("quality_count") or 0)
        state["round_deliveries"] = completed_deliveries
        state["step"] = "paused_delivery"
        state["delivery_error"] = "All selected qualities were delivered, but the completed episode counter could not be saved. Retry will safely resume without resending delivered qualities."
        _persist_state(uid, state)
        tg("sendMessage", {
            "chat_id": uid,
            "text": "⏸ Anime progress save failed.\n\n" + state["delivery_error"],
            "reply_markup": {"inline_keyboard": [
                [{"text": "Retry", "callback_data": "anime:retry"}],
                [{"text": "Cancel", "callback_data": "anime:cancel"}],
            ]},
        })
        return

    tg("sendMessage", {
        "chat_id": uid,
        "text": f"Episode round {round_number:,} complete. All selected qualities delivered.\n" +
                ("\n".join(report) if report else "All qualities were already delivered."),
        "reply_markup": {"remove_keyboard": True},
    })

    for post in posts:
        markup = post.get("reply_markup") or {}
        for row in markup.get("inline_keyboard") or []:
            for button in row or []:
                if isinstance(button, dict):
                    button.pop("url", None)
        for button in post.get("_button_refs") or []:
            button["old_url"] = ""
    state["step"] = "links"
    state["link_index"] = 0
    state["link_received_indices"] = []
    _cleanup_prompt(tg, uid, state)
    if not (state.get("button_refs") or []):
        if _anime_queue_task_finished(tg, uid, state):
            return
        _delete_saved_state(uid)
        tg("sendMessage", {"chat_id": uid, "text": "Anime round sent, but no inline buttons were found. Process ended."})
        return
    _persist_state(uid, state)
    _ask_link(tg, uid, state)


def _send_round(tg, uid, state):
    posts = state["posts"]
    if state.get("quality_mode") == "multiple":
        _send_multiple_qualities_round(tg, uid, state)
        return
    destinations = list(state.get("destinations") or [])
    if not destinations:
        destinations = [{"id": int(state.get("destination_id") or 0), "title": str(state.get("destination_id") or "Unknown")}]

    post_counts = state.get("post_counts")
    if not isinstance(post_counts, list) or len(post_counts) != len(posts):
        legacy_count = max(0, int(state.get("count") or 0))
        post_counts = [legacy_count] * len(posts)
    else:
        post_counts = [max(0, int(value or 0)) for value in post_counts]

    shift = max(0, int(state.get("quality_shift") or 0))
    post_quality_counts = state.get("post_quality_counts")
    if not isinstance(post_quality_counts, list) or len(post_quality_counts) != len(posts):
        legacy_quality = max(0, int(state.get("quality_count") or 0))
        per_post_legacy = legacy_quality if len(posts) == 1 else legacy_quality // max(1, len(posts))
        post_quality_counts = [per_post_legacy] * len(posts)
    else:
        post_quality_counts = [max(0, int(value or 0)) for value in post_quality_counts]

    start_stage = max(0, min(3, int(state.get("quality_start") or 0)))
    stage_limit = (4 - start_stage) * shift if shift else 0
    round_number = int(state.get("count") or 0) + 1
    delivered = state.setdefault("round_deliveries", {})
    report = []
    delivery_failed = False

    # Keep the delivery ledger in sync with each confirmed destination.
    for index, post in enumerate(posts, 1):
        post_index = index - 1
        quality_done = post_quality_counts[post_index]
        if shift and quality_done >= stage_limit:
            continue
        stage = min(3, start_stage + quality_done // shift) if shift else start_stage
        local_count = (quality_done % shift) + 1 if shift else post_counts[post_index] + 1
        pending = [
            destination for destination in destinations
            if not delivered.get(
                f"{int(destination.get('id') or destination.get('chat_id') or 0)}:{post_index}"
            )
        ]
        results = _send_destinations_in_order(tg, pending, post, local_count, stage, uid=uid, state=state, part=post_index)
        post_failed = False
        for destination, destination_id, result in results:
            delivery_key = f"{destination_id}:{post_index}"
            if not result.get("ok"):
                delivery_failed = True
                post_failed = True
                state["step"] = "paused_delivery"
                state["delivery_error"] = (
                    f"Destination {destination.get('title') or destination_id}, Post {index}: "
                    + str(result.get("description") or "Telegram rejected the post")[:300]
                )
                state["delivery_progress"] = {
                    "round": round_number, "destination_id": destination_id,
                    "post_index": post_index,
                }
                _persist_state(uid, state)
                continue
            message_id = int(((result.get("result") or {}).get("message_id") or 0))
            delivered[delivery_key] = {
                "message_id": message_id, "destination_id": destination_id,
                "post_index": post_index,
            }
            if not _persist_state(uid, state):
                delivery_failed = True
                post_failed = True
                state["step"] = "paused_delivery"
                state["delivery_error"] = (
                    f"Post {index} delivered, but its progress could not be saved. "
                    "Process paused to avoid an accidental duplicate."
                )
                _persist_state(uid, state)
                break
            _pin_confirmed(tg, uid, state, destination_id, message_id)
            report.append(f"{destination.get('title') or destination_id} · Post {index}: sent")
        if post_failed:
            break

    if delivery_failed:
        if state.get("range_processing"):
            state["range_processing"]=False
            state["step"]="paused_delivery"
            _persist_state(uid,state)
            panel_id=int(state.get("range_panel_id") or 0)
            payload={"chat_id":uid,"text":"Anime delivery paused.\n\n"+str(state.get("delivery_error") or "Telegram delivery failed.")+
                "\n\nRetry will resume from this exact position. Delivered posts are retained in the saved progress.",
                "reply_markup":{"inline_keyboard":[[{"text":"Retry","callback_data":"anime:range_retry"}],
                                                [{"text":"Cancel","callback_data":"anime:cancel"}]]}}
            if panel_id:
                payload["message_id"]=panel_id
                tg("editMessageText",payload)
            else:
                result=tg("sendMessage",payload)
                if result.get("ok"): state["range_panel_id"]=int((result.get("result") or {}).get("message_id") or 0)
            _persist_state(uid,state)
        else:
            tg("sendMessage", {
                "chat_id": uid,
                "text": "⏸ Anime delivery paused.\n\n" + str(state.get("delivery_error") or "Telegram delivery failed.") +
                "\n\nRetry will skip posts already delivered and resume from the last saved position.",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Retry", "callback_data": "anime:retry"}],
                    [{"text": "Cancel", "callback_data": "anime:cancel"}],
                ]},
            })
        return

    # All destinations received every post: now advance counters exactly once.
    for index in range(len(posts)):
        if shift and post_quality_counts[index] >= stage_limit:
            continue
        post_counts[index] += 1
        if shift:
            post_quality_counts[index] = min(stage_limit, post_quality_counts[index] + 1)

    state["post_counts"] = post_counts
    state["post_quality_counts"] = post_quality_counts
    state["count"] = max(post_counts or [round_number])
    state["quality_count"] = min(post_quality_counts or [0])
    state["round_deliveries"] = {}
    state.pop("delivery_error", None)
    state.pop("delivery_progress", None)
    if not state.get("range_processing") and not state.get("queue_task_active"):
        tg("sendMessage", {
            "chat_id": uid,
            "text": f"Anime round {round_number:,} complete.\n" + ("\n".join(report) if report else "All posts were already delivered."),
            "reply_markup": {"remove_keyboard": True},
        })

    if shift and all(value >= stage_limit for value in post_quality_counts):
        if _anime_queue_task_finished(tg, uid, state):
            return
        _delete_saved_state(uid)
        labels = ("480p", "720p", "1080p", "4K")
        sequence = " → ".join(labels[start_stage:])
        tg("sendMessage", {"chat_id": uid, "text": "Quality sequence complete: {}. Anime process stopped.".format(sequence)})
        return

    for post in state["posts"]:
        markup = post.get("reply_markup") or {}
        for row in markup.get("inline_keyboard") or []:
            for button in row or []:
                if isinstance(button, dict):
                    button.pop("url", None)
        for button in post.get("_button_refs") or []:
            button["old_url"] = ""
    state["step"] = "links"
    state["link_index"] = 0
    state["link_received_indices"] = []
    _cleanup_prompt(tg, uid, state)
    if state.get("range_processing"):
        # Persist the completed round counters and next cursor in one document write.
        # This closes the crash window between a round commit and cursor advancement.
        state["range_delivery_cursor"] = max(0, int(state.get("range_delivery_cursor") or 0)) + 1
        state["step"] = "range_processing"
        if not _persist_state(uid, state):
            state.update(step="paused_delivery", range_processing=False)
            state["range_delivery_cursor"] -= 1
            state["round_deliveries"] = delivered
            _anime_process_panel_edit(tg, uid, state, "Progress could not be saved. Retry to confirm the completed round.",
                                      {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:range_retry"}]]})
        return
    if state.get("queue_task_active") and not shift and _anime_queue_task_finished(tg, uid, state):
        return
    if not (state.get("button_refs") or []):
        if _anime_queue_task_finished(tg, uid, state):
            return
        _delete_saved_state(uid)
        tg("sendMessage", {"chat_id": uid, "text": "Anime round sent, but no inline buttons were found to update. The repeated-link workflow has ended; add buttons to the source posts and run /anime again."})
        return
    _persist_state(uid, state)
    _ask_link(tg, uid, state)

def _anime_auto_prompt_range(tg, uid, state, notice=None):
    state["step"] = "auto_source_last" if notice and state.get("auto_source_first_id") else "auto_source_first"
    state["auto_generated_links"] = True
    _persist_state(uid, state)
    text = notice or (
        "Automatic Anime Links\n\n"
        "Forward the FIRST message from your database channel. "
        "After that, forward the LAST message from the same channel. "
        "The configured helper bots will collect the range, generate links, and "
        "the existing Anime link scanner will map them to your buttons."
    )
    markup = {"inline_keyboard": [
        [{"text": "Manual Link Entry", "callback_data": "anime:auto:manual"}],
        [{"text": "Cancel", "callback_data": "anime:cancel"}],
    ]}
    if not state.get("queue_task_active"):
        markup["inline_keyboard"].append(_back_row(state["step"]))
    if state.get("animeT_process") or state.get("queue_task_active"):
        result = _anime_process_panel_edit(tg, uid, state, text, markup)
        if result:
            mid = int(
                state.get("animeT_status_message_id")
                or state.get("animeT_details_message_id")
                or state.get("range_panel_id")
                or state.get("animeT_panel_id")
                or state.get("anime_posts_panel_id")
                or 0
            )
        else:
            mid = 0
    else:
        result = tg("sendMessage", {
            "chat_id": int(uid), "text": text,
            "reply_markup": markup,
        })
        mid = int((result.get("result") or {}).get("message_id") or 0) if result.get("ok") else 0
    if mid:
        if mid not in state.setdefault("prompt_ids", []):
            state["prompt_ids"].append(mid)
    _persist_state(uid, state)
    return result


def _reconnect_prompt(tg, uid, state):
    text = "Restore MTProto access and reconnect to continue the saved task."
    markup = {"inline_keyboard": [
        [{"text": "Reconnect & Continue", "callback_data": "anime:auto:reconnect"}],
        [{"text": "Manual Link Entry", "callback_data": "anime:auto:manual"}],
        [{"text": "Cancel", "callback_data": "anime:cancel"}]]}
    if not _anime_process_panel_edit(tg, uid, state, text, markup):
        result = tg("sendMessage", {"chat_id": uid, "text": text, "reply_markup": markup})
        if result.get("ok"):
            state["reconnect_panel_id"] = result["result"]["message_id"]
            _persist_state(uid, state)
    else:
        state["reconnect_panel_id"] = _anime_process_message_id(state)
        _persist_state(uid, state)
    return True


def _anime_auto_range_worker(tg, uid, state, source_chat, first_id, last_id):
    try:
        import asyncio
        from features.anime_autolinks import run_range

        if not state.get("animeT_task_id"):
            state["animeT_task_id"] = secrets.token_hex(12)
        if _anime_generated_link_collection() is None:
            raise RuntimeError("MongoDB generated-link storage is unavailable.")
        if not _anime_generated_links_clear(uid, state):
            raise RuntimeError("MongoDB could not clear stale generated-link records.")
        _persist_state(uid, state)

        def status(message):
            with _LOCK:
                if _get_state(uid) is not state or state.get("step") != "auto_generating":
                    return
            status_id = int(state.get("animeT_status_message_id") or state.get("animeT_details_message_id") or 0)
            if status_id:
                title, season = _anime_process_identity(state)
                status_text = _anime_process_details_text(state, int(state.get("animeT_process_number") or 1), "Generating Links...") + "\n\n" + str(message)[:2000]
                tg("editMessageText", {"chat_id": int(uid), "message_id": status_id, "text": status_text,
                                     "reply_markup": {"inline_keyboard": []}})
            else:
                result = tg("sendMessage", {"chat_id": int(uid), "text": str(message)[:3500]})
                if result.get("ok"):
                    mid = int((result.get("result") or {}).get("message_id") or 0)
                    if mid:
                        state.setdefault("prompt_ids", []).append(mid)
                        _persist_state(uid, state)

        pending_link_payloads = []

        def persist_link_payload(payload):
            pending_link_payloads.append(payload)
            if len(pending_link_payloads) >= 100:
                _anime_generated_links_store_batch(uid, state, pending_link_payloads)
                pending_link_payloads.clear()

        def save_progress(progress):
            with _LOCK:
                if _get_state(uid) is not state or state.get("step") != "auto_generating":
                    raise RuntimeError("Task stopped.")
                state["mt_progress"] = progress
                if not _persist_state(uid, state):
                    raise RuntimeError("Cannot save helper progress.")

        status.save_progress = save_progress
        status.progress_state = state.get("mt_progress")
        result = asyncio.run(run_range(
            source_chat, first_id, last_id, status,
            payload_callback=persist_link_payload,
        ))
        if pending_link_payloads:
            _anime_generated_links_store_batch(uid, state, pending_link_payloads)
        links_chat, first_link_id, last_link_id, _configured_chat, generated_ids, _generated_payloads = result
        with _LOCK:
            if _get_state(uid) is not state or state.get("step") != "auto_generating":
                return
            state["auto_generated_links"] = True
            state["auto_link_source_chat"] = int(links_chat)
            state["auto_link_first_id"] = int(first_link_id)
            state["auto_link_last_id"] = int(last_link_id)
            state["auto_link_exact_ids"] = [int(item) for item in generated_ids]
            state.pop("auto_link_payloads", None)
            _persist_state(uid, state)
        started = _anime_start_links_range(
            tg, uid, state, links_chat, first_link_id, last_link_id,
            exact_ids=generated_ids, direct_messages=True,
        )
        if started:
            state.pop("auto_link_exact_ids", None)
            _persist_state(uid, state)
    except Exception as exc:
        with _LOCK:
            if _get_state(uid) is not state:
                return
            state["step"] = "auto_error"
            from features.anime_autolinks import connection_failure
            state["mt_reconnect"] = connection_failure(exc)
            state["auto_error"] = f"{type(exc).__name__}: {exc}"
            _persist_state(uid, state)
        if state.get("mt_reconnect"):
            _ANIME_QUEUE_RUNNING.discard(int(uid))
            return _reconnect_prompt(tg, uid, state)
        error_text = (
            "Automatic link generation stopped safely.\n\n"
            + str(exc)[:2500]
            + "\n\nSwitch to Manual Link Entry or cancel and retry."
        )
        markup = {"inline_keyboard": [
            [{"text": "Manual Link Entry", "callback_data": "anime:auto:manual"}],
            [{"text": "Cancel", "callback_data": "anime:cancel"}],
        ]}
        if state.get("animeT_process") or state.get("queue_task_active"):
            error_text = (
                _anime_process_details_text(
                    state, int(state.get("animeT_process_number") or 1), "Link generation failed"
                )
                + "\n\n" + error_text
            )
            _anime_process_panel_edit(tg, uid, state, error_text, markup)
        else:
            tg("sendMessage", {
                "chat_id": int(uid), "text": error_text, "reply_markup": markup,
            })


def _ask_links_or_auto(tg, uid, state):
    # /anime stays exactly on its original manual-link path.
    # Only configured /anime queue processes use MTProto automation.
    if state.get("animeT_process"):
        _anime_auto_prompt_range(tg, uid, state)
    else:
        _ask_link(tg, uid, state)


def _ask_link(tg, uid, state):
    refs = state.get("button_refs") or []
    received = set(int(value) for value in (state.get("link_received_indices") or []))
    idx = next((i for i in range(len(refs)) if i not in received), len(refs))
    state["link_index"] = idx
    if idx >= len(refs):
        _animeT_setup_complete(tg, uid, state)
        return
    ref = refs[idx]
    post_number = int(ref["post_index"]) + 1
    row_number = int(ref["row"]) + 1
    button_number = int(ref["index"]) + 1
    prompt_text = (
        f"<b><u>Round {int(state.get('count') or 0) + 1:,}</u></b>\n\n"
        f"<i>Set link for Post {post_number} → Row {row_number} → Button {html.escape(str(ref['text'] or 'Button'))}:\n\n"
        "Send the new http://, https:// or tg:// link for THIS exact button. "
        "Links are applied in this displayed order. Send /cancel to stop.</i>"
    )
    markup = {"inline_keyboard": [[{"text": "Cancel", "callback_data": "anime:cancel"}]]}
    if state.get("animeT_process") or state.get("queue_task_active"):
        process_text = (
            f"Round {int(state.get('count') or 0) + 1:,}\n\n"
            f"Set link for Post {post_number} → Row {row_number} → "
            f"Button {str(ref['text'] or 'Button')}.\n\n"
            "Send the new http://, https:// or tg:// link for this exact button."
        )
        if _anime_process_panel_edit(tg, uid, state, process_text, markup):
            return
        result = tg("sendMessage", {
            "chat_id": int(uid), "text": process_text, "reply_markup": markup,
        })
    else:
        result = tg("sendMessage", {
            "chat_id": int(uid), "text": prompt_text, "parse_mode": "HTML",
            "reply_markup": markup,
        })
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            if state.get("animeT_process") or state.get("queue_task_active"):
                state["animeT_status_message_id"] = mid
                state["animeT_details_message_id"] = mid
                state["animeT_panel_id"] = mid
                state["anime_posts_panel_id"] = mid
                state["range_panel_id"] = mid
                if not _persist_state(uid, state):
                    tg("sendMessage", {
                        "chat_id": int(uid),
                        "text": "The replacement /anime process panel could not be saved in MongoDB. Link input remains active, but restart recovery is unavailable until the database is restored.",
                    })
            if mid not in state.setdefault("prompt_ids", []):
                state["prompt_ids"].append(mid)
    else:
        print(f"ANIME PROMPT ERROR uid={uid}: {result}", flush=True)
    

def _prepare_links(state):
    start, error = _count_start(state.get("posts") or [])
    if error:
        return error
    # count stores the completed round index; token-specific starts and
    # multipliers are applied by _count_token_value from the message ordinal.
    state["count_start"] = int(start)
    state["count"] = 0
    refs = []
    for pi, post in enumerate(state.get("posts") or []):
        buttons = _buttons(post)
        post["_button_refs"] = buttons
        for button in buttons:
            refs.append({"post_index": pi, "row": button["row"], "index": button["index"], "text": button["text"], "old_url": button.get("old_url") or ""})
    state["button_refs"] = refs
    state["link_index"] = 0
    state["link_received_indices"] = []
    state["step"] = "links"
    return ""


def _bulk_has_count_token(state):
    posts = state.get("posts") or []
    button_index = state.get("bulk_button_post_index")
    candidates = [posts[button_index]] if isinstance(button_index, int) and 0 <= button_index < len(posts) else posts
    return any(_COUNT_TOKEN_PATTERN.search(str(post.get(field) or ""))
               for post in candidates for field in ("text", "caption"))


def _anime_range_report_text(state):
    links = state.get("range_episode_links") or {}
    start, step = _bulk_count_spec(state)
    qualities = sorted({q for ref in (state.get("button_refs") or [])
                        if (q := _bulk_detect_quality(ref.get("text") or ""))},
                       key=_quality_order)
    valid_found = sorted(ep for ep in links if ep >= start and (ep-start) % step == 0)
    count_mode = _bulk_has_count_token(state)
    if count_mode:
        last_ep = max(valid_found) if valid_found else start-step
        episodes = list(range(start, last_ep+1, step)) if last_ep >= start else []
    else:
        # Without a count token, sparse detected episode IDs are separate rounds;
        # never invent intervening episode IDs for movies/specials.
        episodes = valid_found
        last_ep = max(episodes) if episodes else None
    missing = [(ep, [q for q in qualities if q not in links.get(ep, {})]) for ep in episodes]
    missing = [(ep, qs) for ep, qs in missing if qs]
    auto_scan = bool(state.get("auto_generated_links"))
    scan_failed = bool(state.get("range_scan_failed_ids") or state.get("range_scan_issues"))
    complete = bool(qualities) and not missing and bool(episodes) and not scan_failed
    mapped = sum(len(v) for v in links.values())
    lines = [
        "Anime Range Scan Report",
        (f"Detected episode range: {start}–{last_ep}" if count_mode and episodes
         else ("Detected episodes: " + ", ".join(map(str, episodes)) if episodes else "No episode links detected.")),
        f"Links detected: {mapped}",
        f"Rounds detected: {len(episodes)}",
        f"Complete rounds: {len(episodes)-len(missing)}",
        f"Missing rounds: {len(missing)}",
    ]
    if not qualities:
        lines.append("Quality labels could not be detected from the post buttons. Add clear quality labels (480p, 720p, 1080p, or 4K) and scan again.")
    elif missing:
        lines.append("Missing links: " + ", ".join(f"{ep} ({'/'.join(qs)})" for ep, qs in missing[:100]))
        lines.append("Send the missing episode links to complete the range. Done will appear only when the entire range is complete.")
    elif complete:
        lines.append("All detected episode links are complete. Press Done to start delivery.")
    else:
        lines.append("No complete episode mapping is available yet.")
    failed_ids = state.get("range_scan_failed_ids") or []
    issues = state.get("range_scan_issues") or []
    if failed_ids:
        lines.append("Source message forwarding failures: " + ", ".join(map(str, failed_ids[:100])))
    if issues:
        lines.append("Link detection issues: " + "; ".join(issues[:50]))
    if auto_scan and (failed_ids or issues):
        lines.append("Automatic mapping validation failed. Delivery is blocked to prevent wrong links. Use Manual Link Entry to correct the missing/ambiguous items.")
    return "\n".join(lines), episodes, complete, missing


def _range_expected_qualities(state):
    return sorted(
        {
            quality
            for ref in (state.get("button_refs") or [])
            if (quality := _bulk_detect_quality(ref.get("text") or ""))
        },
        key=_quality_order,
    )


def _manual_range_link_target(state, metadata):
    """Map a manually supplied URL to explicit metadata or the next expected slot."""
    qualities = _range_expected_qualities(state)
    if not qualities:
        return None, None, "No quality labels could be read from the template buttons."

    links = state.setdefault("range_episode_links", {})
    episode = _bulk_detect_episode(metadata)
    quality = _bulk_detect_quality(metadata)
    _, _, _, missing = _anime_range_report_text(state)

    if episode is None:
        if missing:
            episode = missing[0][0]
        elif _bulk_has_count_token(state):
            start, step = _bulk_count_spec(state)
            valid_episodes = [
                int(value) for value in links
                if str(value).isdigit() and int(value) >= start
                and (int(value) - start) % step == 0
            ]
            episode = max(valid_episodes) + step if valid_episodes else start
        else:
            return None, None, "Include the episode number when the template has no {count} variable."

    if _bulk_has_count_token(state) and _bulk_episode_ordinal(state, episode) is None:
        start, step = _bulk_count_spec(state)
        return None, None, f"Episode must follow the configured count sequence starting at {start} with step {step}."

    present = links.get(int(episode), {})
    missing_qualities = [item for item in qualities if item not in present]
    if quality is None:
        if missing_qualities:
            quality = missing_qualities[0]
        elif len(qualities) == 1:
            quality = qualities[0]
        else:
            return None, None, f"Episode {episode} already has all expected links. Include the intended quality label."
    if quality not in qualities:
        return None, None, f"Quality {quality} is not present on the template buttons."
    return int(episode), quality, ""


def _retry_source(state):
    chat = state.get("bulk_source_chat_id") or state.get("auto_link_source_chat")
    first = state.get("bulk_range_first_id") or state.get("auto_link_first_id")
    last = state.get("bulk_range_last_id") or state.get("auto_link_last_id")
    exact = state.get("range_exact_source_ids") or state.get("range_scan_exact_ids") or state.get("auto_link_exact_ids")
    if not (chat and first and last) or (state.get("auto_generated_links") and not exact):
        return None
    if state.get("range_delivery_cursor") or state.get("round_deliveries") or state.get("range_processing"):
        return None
    return int(chat), int(first), int(last), exact



def _anime_range_panel(tg, uid, state, notice=None):
    report, episodes, complete, missing = _anime_range_report_text(state)
    if notice:
        report += "\n\n" + str(notice)
    buttons = []
    if complete and state.get("step") in {"range_ready", "range_incomplete"}:
        buttons.append([{"text":"Done","callback_data":"anime:range_done"}])
    elif state.get("step") == "range_incomplete":
        if _retry_source(state):
            buttons.append([{"text": "Retry Scan", "callback_data": "anime:rescan"}])
        if state.get("range_manual_mode"):
            if state.get("range_episode_links"):
                buttons.append([{"text":"Finish Manual Links","callback_data":"anime:range_manual_done"}])
        else:
            buttons.append([{"text":"Add Manual Links","callback_data":"anime:range_manual"}])
        if state.get("queue_task_active"):
            buttons.append([{"text":"Skip Process","callback_data":"anime:range_skip"}])
    elif state.get("step") == "range_skip_confirm":
        buttons.extend([
            [{"text":"Confirm Skip","callback_data":"anime:range_skip_confirm"}],
            [{"text":"Continue Adding Links","callback_data":"anime:range_skip_cancel"}],
        ])
    payload = {"chat_id":int(uid), "text":report[:3900],
               "reply_markup":{"inline_keyboard":buttons}}
    panel_id = int(state.get("range_panel_id") or 0)
    if panel_id:
        payload["message_id"]=panel_id
        result=tg("editMessageText",payload)
    else:
        result=tg("sendMessage",payload)
    if result.get("ok"):
        mid=int((result.get("result") or {}).get("message_id") or panel_id or 0)
        if mid:
            state["range_panel_id"]=mid
    state["range_complete_episodes"]=episodes if complete else []
    state["range_missing_quality"]=missing
    state["step"]="range_ready" if complete else "range_incomplete"
    _persist_state(uid,state)
    # For AnimeT, finish mapping then collect per-process starter messages
    # before saving the task into its sequential queue. /anime retains its
    # original manual workflow and never invokes MTProto automation.
    if complete and state.get("auto_generated_links") and state.get("animeT_process") and not state.get("animeT_starters_configured"):
        state["step"] = "animeT_starters"
        state["animeT_starter_messages"] = []
        _persist_state(uid, state)
        if state.get("range_panel_id"):
            tg("editMessageText", {"chat_id": int(uid), "message_id": int(state["range_panel_id"]), "text": "Links mapped. Now configure starter messages for this AnimeT process (up to 20), or choose None."})
        _animeT_starters_prompt(tg, uid, state)
        return complete
    # Legacy auto-link delivery fallback; explicitly not used by /anime,
    # which collects starter messages and saves into the sequential queue.
    if complete and state.get("auto_generated_links") and not state.get("animeT_process") and not state.get("range_auto_delivery_started"):
        state["range_auto_delivery_started"] = True
        state["range_delivery_cursor"] = 0
        state["range_processing"] = True
        state["step"] = "range_processing"
        _persist_state(uid, state)
        if state.get("range_panel_id"):
            tg("editMessageText", {
                "chat_id": int(uid), "message_id": int(state["range_panel_id"]),
                "text": "All generated links mapped successfully. Automatic Anime delivery is starting.",
            })
        threading.Thread(
            target=_anime_range_delivery_worker,
            args=(tg, int(uid), state, episodes, False),
            daemon=True, name=f"anime-auto-delivery-{int(uid)}",
        ).start()
    return complete


def _anime_links_range_worker(tg, uid, state, first_id, last_id, source_chat_id, exact_ids=None, direct_messages=None):
    expected_qualities = sorted({q for ref in (state.get("button_refs") or [])
                                 if (q := _bulk_detect_quality(ref.get("text") or ""))},
                                key=_quality_order)
    links_by_episode, failed_ids, issues = {}, [], []
    scan_ids = sorted(set(int(x) for x in exact_ids)) if exact_ids is not None else list(range(int(first_id), int(last_id) + 1))
    use_direct = direct_messages is not None
    direct_by_id = None
    if use_direct and direct_messages is not True:
        direct_by_id = {
            int(item.get("message_id") or 0): item
            for item in (direct_messages or [])
        }

    def forward_one(source_id):
        try:
            return telegram_limits.call(tg, "forwardMessage", {
                "chat_id": int(uid), "from_chat_id": int(source_chat_id),
                "message_id": int(source_id), "disable_notification": True,
            })
        except Exception as exc:
            return {"ok": False, "description": str(exc)}

    # Increase scan concurrency moderately (5 -> 8) for faster detection.
    # Mapping remains metadata-driven, never positional; Telegram flood waits
    # are retried per source message and failed IDs are reported for recovery.
    batch_size = 8
    for batch_start in range(0, len(scan_ids), batch_size):
        with _LOCK:
            if _get_state(uid) is not state or state.get("step") != "links_range_scanning":
                return
        batch = scan_ids[batch_start:batch_start + batch_size]
        if use_direct:
            if direct_messages is True:
                try:
                    batch_by_id = _anime_generated_links_load(uid, state, batch)
                except Exception as exc:
                    with _LOCK:
                        if _get_state(uid) is not state or state.get("step") != "links_range_scanning":
                            return
                        state["step"] = "range_incomplete"
                        state["range_scan_issues"] = ["Generated link database read failed."]
                        _persist_state(uid, state)
                    _anime_range_panel(tg, uid, state, "Retry Scan reads the original generated messages.")
                    return
            else:
                batch_by_id = {source_id: direct_by_id.get(source_id) for source_id in batch}
            results = [batch_by_id.get(source_id) for source_id in batch]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(batch))) as pool:
                results = list(pool.map(forward_one, batch))
        for source_id, result in zip(batch, results):
            if use_direct:
                if result is None:
                    failed_ids.append(source_id)
                    issues.append(f"Generated channel message {source_id}: message content was not captured.")
                    continue
                parsed_message = result
            else:
                if not isinstance(result, dict) or not result.get("ok"):
                    failed_ids.append(source_id)
                    issues.append(f"Source message {source_id}: forward failed ({str((result or {}).get('description') or 'unknown error')[:120]})")
                    continue
                parsed_message = result.get("result") or {}
            extracted_links = _bulk_extract_links(parsed_message)
            mapped_any = False
            for url, metadata in extracted_links:
                episode = _bulk_detect_episode(metadata)
                quality = _bulk_detect_quality(metadata)
                if url and episode is not None and quality in expected_qualities:
                    entry = links_by_episode.setdefault(int(episode), {})
                    if quality not in entry:
                        entry[quality] = url
                        mapped_any = True
                    elif entry[quality] != url:
                        issues.append(f"Episode {episode} {quality}: conflicting duplicate (source message {source_id})")
                    else:
                        mapped_any = True
            if not mapped_any:
                issues.append(f"Source message {source_id}: link, episode, or quality not detected")
            if not use_direct:
                forwarded_mid = int((result.get("result") or {}).get("message_id") or 0)
                if forwarded_mid:
                    _delete(tg, uid, forwarded_mid)
    with _LOCK:
        if _get_state(uid) is not state or state.get("step") != "links_range_scanning":
            return
        state.pop("range_rescanning", None)
        state["range_episode_links"] = links_by_episode
        state["range_scan_failed_ids"] = failed_ids
        state["range_scan_issues"] = issues
        state["range_scan_exact_ids"] = list(scan_ids) if exact_ids is not None else None
        state["step"] = "range_incomplete"
        state["range_processing"] = False
        _persist_state(uid, state)
        _cleanup_prompt(tg, uid, state)
    if direct_messages is True:
        _anime_generated_links_clear(uid, state)
    if direct_messages is not None:
        _report, complete_episodes, complete, missing = _anime_range_report_text(state)
        if complete and not failed_ids and not issues:
            state["range_delivery_cursor"] = 0
            state["range_processing"] = True
            state["step"] = "range_processing"
            _persist_state(uid, state)
            _anime_range_delivery_worker(tg, int(uid), state, complete_episodes, False)
            return
    _anime_range_panel(tg, uid, state, "Link mapping scan complete.")

def _anime_range_delivery_worker(tg, uid, state, complete_episodes, resume=False):
    links_by_episode=state.get("range_episode_links") or {}
    posts=state.get("posts") or []
    start,step=_bulk_count_spec(state)
    episodes=list(complete_episodes or state.get("range_complete_episodes") or [])
    cursor=max(0,int(state.get("range_delivery_cursor") or 0))
    state["range_processing"]=True
    state["step"]="range_processing"
    _persist_state(uid,state)
    for position in range(cursor,len(episodes)):
        episode=int(episodes[position])
        with _LOCK:
            if _get_state(uid) is not state or state.get("step")!="range_processing":
                return
        ordinal=((episode-start)//step)+1 if _bulk_has_count_token(state) else position+1
        for post in posts:
            markup=post.get("reply_markup") or {}
            for row in markup.get("inline_keyboard") or []:
                for button in row or []:
                    if isinstance(button,dict):
                        quality=_bulk_detect_quality(button.get("text") or "")
                        if quality and quality in links_by_episode.get(episode,{}):
                            button["url"]=links_by_episode[episode][quality]
        state["count"]=ordinal-1
        state["post_counts"]=[ordinal-1]*len(posts)
        state["post_quality_counts"]=[0]*len(posts)
        if not resume or position!=cursor:
            state["round_deliveries"]={}
        state["range_current_episode"]=episode
        state["range_delivery_cursor"]=position
        state["step"]="range_processing"
        state["range_processing"]=True
        _persist_state(uid,state)
        panel_id=int(state.get("range_panel_id") or 0)
        if panel_id:
            progress = "Anime Range delivery in progress."
            if state.get("animeT_process"):
                progress = _anime_process_details_text(
                    state, int(state.get("animeT_process_number") or 1), "Processing..."
                )
            progress += "\n\nRound {}/{} · Episode {}\nCompleted rounds: {}\nRemaining rounds: {}".format(
                position+1, len(episodes), episode, position, len(episodes)-position
            )
            _anime_process_panel_edit(tg, uid, state, progress)
        _send_round(tg,uid,state)
        if state.get("step")!="range_processing" or not state.get("range_processing"):
            return
        # Cursor was advanced atomically with the completed round counters in _send_round.
        resume=False
    state["range_processing"]=False
    state["range_delivery_cursor"]=len(episodes)
    report,_,_,_= _anime_range_report_text(state)
    report += "\n\n✨ Delivery complete. Delivered all " + str(len(episodes)) + " rounds."
    if state.get("queue_task_active") and _anime_process_message_id(state):
        return _finish_report(tg, uid, state, report)
    state["step"] = "range_complete"
    _persist_state(uid, state)
    panel_id=int(state.get("range_panel_id") or 0)
    if panel_id:
        tg("editMessageText",{"chat_id":uid,"message_id":panel_id,"text":report,
            "reply_markup":{"inline_keyboard":[]}})
    else:
        tg("sendMessage",{"chat_id":uid,"text":report})
    if _anime_queue_task_finished(tg, uid, state):
        return
    _delete_saved_state(uid)




def _anime_start_links_range(tg, uid, state, first_chat, first_mid, last_mid, exact_ids=None, direct_messages=None):
    if int(last_mid) < int(first_mid):
        if state.get("animeT_process"):
            _anime_process_panel_edit(tg, uid, state, "The last message ID must be greater than the first message ID. Forward the correct range.")
        else:
            _send_prompt(tg, uid, state, "The last message ID must be greater than the first message ID. Forward the correct range.")
        state["step"] = "links"
        return False
    if int(last_mid) - int(first_mid) + 1 > 10000:
        if state.get("animeT_process"):
            _anime_process_panel_edit(tg, uid, state, "The maximum range is 10,000 source messages. Select a smaller range.")
        else:
            _send_prompt(tg, uid, state, "The maximum range is 10,000 source messages. Select a smaller range.")
        state["step"] = "links"
        return False
    state["range_episode_links"] = {}
    state["range_processing"] = False
    state["step"] = "links_range_scanning"
    state["bulk_source_chat_id"] = int(first_chat)
    state["bulk_range_first_id"] = int(first_mid)
    state["bulk_range_last_id"] = int(last_mid)
    state["range_exact_source_ids"] = [int(item) for item in exact_ids] if exact_ids is not None else None
    _persist_state(uid, state)
    scan_desc = "exact generated IDs ({})".format(len(exact_ids)) if exact_ids is not None else f"{int(first_mid):,}–{int(last_mid):,}"
    if state.get("animeT_process"):
        process_number = int(state.get("animeT_process_number") or 1)
        _anime_process_panel_edit(
            tg, uid, state,
            _anime_process_details_text(state, process_number, "Scanning Generated Links...")
            + f"\n\nScanning {scan_desc}.",
        )
    else:
        _send_prompt(tg, uid, state, f"Links range scan started: {scan_desc}.")
    threading.Thread(target=_anime_links_range_worker,
        args=(tg, int(uid), state, int(first_mid), int(last_mid), int(first_chat), exact_ids, direct_messages),
        daemon=True, name=f"anime-links-range-{int(uid)}").start()
    return True



# ---------------------------------------------------------------------------
# Bulk episode link collection and delivery
# ---------------------------------------------------------------------------
_BULK_TIMERS = {}
_BULK_TIMER_LOCK = threading.RLock()
_BULK_QUALITY_STAGE = {"480": 0, "720": 1, "1080": 2, "4k": 3}
_BULK_QUALITY_ALIASES = {
    "480": ("480p", "sd"),
    "720": ("720p", "hd"),
    "1080": ("1080p", "fhd"),
    "4k": ("4k", "2160p", "uhd"),
}
_CAPTION_TRANSLATION = str.maketrans({
    "ᴇ": "e", "ᴘ": "p", "ɪ": "i", "ꜱ": "s", "ᴏ": "o",
    "ᴅ": "d", "ʀ": "r", "ɴ": "n", "ᴜ": "u", "ᴀ": "a", "ᴇ": "e",
    "ᴛ": "t", "ʜ": "h", "ғ": "f", "ʟ": "l", "ᴍ": "m",
})


def _normalise_bulk_text(value):
    value = unicodedata.normalize("NFKC", str(value or "")).translate(_CAPTION_TRANSLATION)
    return re.sub(r"\s+", " ", value).strip().lower()


def _bulk_detect_quality(value):
    """Return a tier only when the caption contains one unambiguous quality."""
    text = _normalise_bulk_text(value)
    field = re.search(r"\bquality\s*[:：=\-]\s*([^\n|]+)", text, re.I)
    candidates = field.group(1) if field else text
    found = set()
    for pattern, quality in (
        (r"(?<![a-z0-9])(?:2160p|4k)(?![a-z0-9])", "4k"),
        (r"(?<![a-z0-9])1080p(?![a-z0-9])", "1080"),
        (r"(?<![a-z0-9])720p(?![a-z0-9])", "720"),
        (r"(?<![a-z0-9])480p(?![a-z0-9])", "480"),
    ):
        if re.search(pattern, candidates, re.I):
            found.add(quality)
    if not found:
        # Aliases such as HD/SD are accepted when explicitly attached to the
        # Quality field, or when the whole metadata is just that alias. Never
        # infer a quality from an anime title containing the word "HD".
        aliases = (
            (r"(?<![a-z0-9])(?:uhd|ultra\s*hd)(?![a-z0-9])", "4k"),
            (r"(?<![a-z0-9])(?:fhd|full\s*hd)(?![a-z0-9])", "1080"),
            (r"(?<![a-z0-9])(?:hd|high\s*definition)(?![a-z0-9])", "720"),
            (r"(?<![a-z0-9])(?:sd|standard\s*definition)(?![a-z0-9])", "480"),
        )
        if field:
            for pattern, quality in aliases:
                if re.search(pattern, candidates, re.I):
                    found.add(quality)
        else:
            standalone = {"uhd": "4k", "fhd": "1080", "hd": "720", "sd": "480"}
            if candidates.strip() in standalone:
                found.add(standalone[candidates.strip()])
    return next(iter(found)) if len(found) == 1 else None


def _quality_order(quality):
    return {"480": 0, "720": 1, "1080": 2, "4k": 3}.get(str(quality), 99)

def _bulk_detect_episode(value):
    text = _normalise_bulk_text(value)
    patterns = (
        r"\bseason\s*\d{1,2}\s*[,.: -]*\s*episode\s*[:#._ -]*0*(\d{1,4})\b",
        r"\bepisode\s*[:#._ -]*0*(\d{1,4})\b",
        r"\bep(?:isode)?\s*(?:no\.?\s*)?[:#._ -]*0*(\d{1,4})\b",
        r"\bs\d{1,2}\s*e\s*0*(\d{1,4})\b",
    )
    for pattern in patterns:
        matches = list(re.finditer(pattern, text, re.I))
        if matches:
            values = {int(match.group(1)) for match in matches if match.group(1)}
            return next(iter(values)) if len(values) == 1 else None
    return None

def _bulk_normalize_url(value):
    """Normalize Telegram and ordinary web URLs without changing their payload."""
    url = str(value or "").strip().rstrip(".,;:!?)]}\"'")
    if not url:
        return ""
    if url.lower().startswith(("tg://", "http://", "https://")):
        return url
    if re.match(r"^(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/", url, re.I):
        return "https://" + url
    if re.match(r"^(?:www\.)?[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?::\d+)?(?:/|$)", url, re.I):
        return "https://" + url
    return ""


def _bulk_extract_links(msg):
    """Return every URL paired with the closest available label/caption metadata."""
    own_parts = [str(msg.get(key) or "") for key in ("text", "caption") if msg.get(key)]
    reply = msg.get("reply_to_message") or {}
    reply_parts = [str(reply.get(key) or "") for key in ("text", "caption") if reply.get(key)]
    quote = msg.get("quote") or {}
    if quote.get("text"):
        reply_parts.append(str(quote["text"]))
    shared_metadata = "\n".join(own_parts + reply_parts)
    found = []

    def add(url, label=""):
        normalized = _bulk_normalize_url(url)
        if not normalized or not _valid_url(normalized):
            return
        label_text = str(label or "")
        # A button's own quality label is authoritative over unrelated quality
        # text in the caption (for example a caption listing every resolution).
        label_quality = _bulk_detect_quality(label_text) if label_text else None
        if label_quality:
            label_text = "Quality: " + {
                "480": "480p", "720": "720p", "1080": "1080p", "4k": "4K",
            }[label_quality]
        metadata_source = shared_metadata
        if label_quality:
            metadata_source = re.sub(
                r"\bquality\s*[:：=-]\s*[^\n|]+", " ", metadata_source, flags=re.I,
            )
            metadata_source = re.sub(
                r"(?<![a-z0-9])(?:2160p|1080p|720p|480p|4k|uhd|fhd)(?![a-z0-9])",
                " ", metadata_source, flags=re.I,
            )
        metadata = "\n".join(part for part in (metadata_source, label_text) if part)
        metadata = re.sub(r"\s+", " ", metadata).strip()
        item = (normalized, metadata)
        if item not in found:
            found.append(item)

    # Hidden text links can carry the quality label while the URL is stored in
    # the entity. Telegram offsets/lengths are UTF-16 code units.
    for text_key, entity_key in (("text", "entities"), ("caption", "caption_entities")):
        source = str(msg.get(text_key) or "")
        encoded = source.encode("utf-16-le")
        for entity in msg.get(entity_key) or []:
            if str(entity.get("type") or "") != "text_link" or not entity.get("url"):
                continue
            label = ""
            try:
                start = max(0, int(entity.get("offset") or 0)) * 2
                end = start + max(0, int(entity.get("length") or 0)) * 2
                label = encoded[start:end].decode("utf-16-le", errors="ignore")
            except (TypeError, ValueError):
                pass
            add(entity["url"], label)

    # Do not merge button labels: each URL must retain its own quality label.
    markup = msg.get("reply_markup") or {}
    for row in markup.get("inline_keyboard") or []:
        for button in row or []:
            if isinstance(button, dict) and button.get("url"):
                add(button["url"], button.get("text") or "")

    # Extract all URLs from message/reply text, including arbitrary HTTP(S)
    # hosts, Telegram deep links, and bare domains.
    pattern = re.compile(
        r"(?:https?://|tg://|(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/|"
        r"(?:www\.)?[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?::\d+)?(?:/[^\s<>]*)?)"
        r"[^\s<>]*",
        re.I,
    )
    for source in own_parts + reply_parts:
        for match in pattern.findall(source):
            add(match)

    return found


def _bulk_extract_link(msg):
    """Extract the first supported URL from text, entities, replies, or inline buttons."""
    links = _bulk_extract_links(msg)
    if links:
        return links[0]
    # Keep metadata available to callers even when no URL was found.
    own_parts = [str(msg.get(key) or "") for key in ("text", "caption") if msg.get(key)]
    reply = msg.get("reply_to_message") or {}
    reply_parts = [str(reply.get(key) or "") for key in ("text", "caption") if reply.get(key)]
    quote = msg.get("quote") or {}
    if quote.get("text"):
        reply_parts.append(str(quote["text"]))
    metadata = re.sub(r"\s+", " ", "\n".join(own_parts + reply_parts)).strip()
    return None, metadata


def _bulk_quality_buttons(post):
    mapping = {}
    errors = []
    for button in _buttons(post):
        quality = _bulk_detect_quality(button.get("text") or "")
        if not quality:
            continue
        if quality in mapping:
            errors.append(f"More than one template button matches {quality}.")
            continue
        mapping[quality] = button
    # A template may intentionally have no buttons. In that case bulk mode
    # still republishes the saved text/media (including stickers) unchanged;
    # detected file-bot quality labels are used only to validate episode links.
    return mapping, errors


def _bulk_prompt(tg, uid, state, ready=False, notice=None):
    total = sum(len(items) for items in (state.get("bulk_links") or {}).values())
    text = notice or (
        f"Bulk links received: {total}.\n"
        + (_bulk_collection_summary(state) if ready else "Waiting 1 second for the next link...")
    )
    markup = {"inline_keyboard": []}
    if ready:        markup["inline_keyboard"].append([{"text": "Done", "callback_data": "anime:bulk_done"}])
    if ready and state.get("step") == "bulk_collect" and _retry_source(state):
        markup["inline_keyboard"].append([{"text": "Retry Scan", "callback_data": "anime:bulk_rescan"}])
    markup["inline_keyboard"].append([{"text": "Cancel", "callback_data": "anime:cancel"}])
    mid = int(state.get("bulk_prompt_id") or 0)
    if mid:
        result = tg("editMessageText", {
            "chat_id": int(uid), "message_id": mid, "text": text,
            "reply_markup": markup,
        })
        if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
            _persist_state(uid, state)
            return result
    result = tg("sendMessage", {"chat_id": int(uid), "text": text, "reply_markup": markup})
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state["bulk_prompt_id"] = mid
            if mid not in state.setdefault("prompt_ids", []):
                state["prompt_ids"].append(mid)
    _persist_state(uid, state)
    return result


def _bulk_idle_ready(uid, tg, generation):
    with _LOCK:
        state = _get_state(uid)
        if not state or state.get("step") != "bulk_collect":
            return
        if int(state.get("bulk_generation") or 0) != int(generation):
            return
        _bulk_prompt(tg, uid, state, ready=True)


def _bulk_schedule_idle(uid, tg, state):
    with _BULK_TIMER_LOCK:
        old = _BULK_TIMERS.pop(int(uid), None)
        if old:
            old.cancel()
        generation = int(state.get("bulk_generation") or 0) + 1
        state["bulk_generation"] = generation
        if state.get("bulk_prompt_id"):
            _bulk_prompt(tg, uid, state, ready=False)
        timer = threading.Timer(1.0, _bulk_idle_ready, args=(int(uid), tg, generation))
        timer.daemon = True
        _BULK_TIMERS[int(uid)] = timer
        timer.start()
    _persist_state(uid, state)


def _bulk_expected_episode(post, ordinal):
    text = str(post.get("text") or "") + "\n" + str(post.get("caption") or "")
    matches = list(_COUNT_TOKEN_PATTERN.finditer(text))
    if not matches:
        return None
    values = set()
    for match in matches:
        rendered = _count_token_value(match, ordinal)
        number = re.search(r"(\d+)\s*$", rendered)
        if not number:
            return None
        values.add(int(number.group(1)))
    return next(iter(values)) if len(values) == 1 else None


def _current_post_count_ordinal(state, post_index):
    posts = state.get("posts") or []
    counts = state.get("post_counts")
    base = max(0, int(counts[post_index] or 0)) if isinstance(counts, list) and len(counts) == len(posts) else max(0, int(state.get("count") or 0))
    shift = max(0, int(state.get("quality_shift") or 0))
    quality_counts = state.get("post_quality_counts")
    if shift:
        quality_done = max(0, int(quality_counts[post_index] or 0)) if isinstance(quality_counts, list) and len(quality_counts) == len(posts) else max(0, int(state.get("quality_count") or 0))
        return (quality_done % shift) + 1
    return base + 1


def _bulk_count_spec(state):
    posts = state.get("posts") or []
    button_index = state.get("bulk_button_post_index")
    candidates = [posts[button_index]] if isinstance(button_index, int) and 0 <= button_index < len(posts) else posts
    for post in candidates:
        for field in ("text", "caption"):
            match = _COUNT_TOKEN_PATTERN.search(str(post.get(field) or ""))
            if match:
                token = match.group(2)
                step = max(1, int(match.group(3) or 1))
                start = step if token is None else (1 if token == "0" else int(token))
                return start, step
    return 1, 1


def _bulk_episode_ordinal(state, episode):
    start, step = _bulk_count_spec(state)
    episode = int(episode)
    if episode < start or (episode - start) % step:
        return None
    return ((episode - start) // step) + 1


def _bulk_collect_link(msg, tg, uid, state, quiet=False, persist=True):
    origin = msg.get("forward_origin") or {}
    source_message_id = int(origin.get("message_id") or msg.get("forward_from_message_id") or msg.get("message_id") or 0)
    dm_message_id = int(msg.get("message_id") or 0)
    url, metadata = _bulk_extract_link(msg)
    preview = re.sub(r"\s+", " ", str(metadata or ""))[:220]

    def record_issue(reason, missing=None):
        state.setdefault("bulk_detection_issues", []).append({
            "source_message_id": source_message_id,
            "forwarded_message_id": dm_message_id,
            "url": url or "",
            "reason": str(reason),
            "missing": list(missing or []),
            "preview": preview,
        })
        if persist:
            _persist_state(uid, state)

    if not url:
        record_issue("No URL found in message.")
        return False
    episode = _bulk_detect_episode(metadata)
    quality = _bulk_detect_quality(metadata)
    if episode is None or quality is None:
        missing = (["episode number"] if episode is None else []) + (["one unambiguous quality"] if quality is None else [])
        record_issue("Could not parse " + " and ".join(missing) + ".", missing)
        return False
    if _bulk_episode_ordinal(state, episode) is None:
        start, step = _bulk_count_spec(state)
        if episode < start:
            state.setdefault("bulk_skipped_before_start", []).append({"episode": episode, "source_message_id": source_message_id})
            if persist:
                _persist_state(uid, state)
            return False
        record_issue(f"Episode {episode} does not match count sequence starting at {start} with step {step}.", ["episode does not match count variable"])
        return False
    expected = set(state.get("bulk_expected_qualities") or [])
    if expected and quality not in expected:
        record_issue(f"Unexpected quality {quality}; template expects {', '.join(expected)}.", [f"unexpected quality {quality}"])
        return False
    links = state.setdefault("bulk_links", {})
    episode_links = links.setdefault(str(episode), {})
    existing = episode_links.get(quality)
    if existing and str(existing.get("url") or "") != url:
        conflict = f"Episode {episode} {quality}: conflicting links in source message {source_message_id}."
        conflicts = state.setdefault("bulk_conflicts", [])
        if conflict not in conflicts:
            conflicts.append(conflict)
        if persist:
            _persist_state(uid, state)
        return False
    if not existing:
        existing = {"url": url, "dm_message_ids": [], "source_message_ids": []}
        episode_links[quality] = existing
    if dm_message_id and dm_message_id not in existing.setdefault("dm_message_ids", []):
        existing["dm_message_ids"].append(dm_message_id)
    if source_message_id and source_message_id not in existing.setdefault("source_message_ids", []):
        existing["source_message_ids"].append(source_message_id)
    state["bulk_link_count"] = sum(len(items) for items in links.values())
    if persist and not _persist_state(uid, state):
        if not quiet:
            tg("sendMessage", {"chat_id": uid, "text": "MongoDB save failed. Link mapping was not confirmed. The message has been kept; check the database before retrying."})
        return False
    if not quiet:
        _bulk_schedule_idle(uid, tg, state)
    return True

def _bulk_collection_summary(state):
    links = state.get("bulk_links") or {}
    expected = list(state.get("bulk_expected_qualities") or [])
    start, step = _bulk_count_spec(state)
    episodes = sorted(int(key) for key in links if str(key).isdigit())
    if not episodes:
        return f"No valid episode links detected yet. Starting episode: {start}."
    last = max(episodes)
    expected_numbers = list(range(start, last + 1, step))
    present = set(episodes)
    gaps = [number for number in expected_numbers if number not in present]
    missing = []
    for episode in episodes:
        absent = [quality for quality in expected if quality not in set((links.get(str(episode)) or {}).keys())]
        if absent:
            missing.append(f"{episode} ({', '.join(absent)})")
    lines = [
        f"Configured first episode: {start}",
        f"Detected episode range: {start}–{last}",
        f"Count step: {step}",
        f"Unique links mapped: {sum(len(items) for items in links.values())}",
        f"Episodes detected: {len(episodes)}",
        f"Missing episode numbers: {len(gaps)}" + (": " + ", ".join(map(str, gaps[:80])) if gaps else ""),
        f"Episodes missing qualities: {len(missing)}" + (": " + "; ".join(missing[:50]) if missing else ""),
        f"Skipped links before start: {len(state.get('bulk_skipped_before_start') or [])}",
        f"Unmapped/ambiguous messages: {len(state.get('bulk_detection_issues') or [])}",
    ]
    lines.append("Tap Done to validate and publish, or send more links.")
    return "\n".join(lines)

def _bulk_validate_links(state):
    links = state.get("bulk_links") or {}
    expected = list(state.get("bulk_expected_qualities") or [])
    if not links:
        return "No valid episode links have been received yet."
    start, step = _bulk_count_spec(state)
    episodes = sorted(int(item) for item in links if str(item).isdigit())
    if episodes:
        expected_numbers = set(range(start, max(episodes) + 1, step))
        missing_numbers = sorted(expected_numbers - set(episodes))
        if missing_numbers:
            return "Missing episode numbers from count start:\n" + ", ".join(map(str, missing_numbers[:100])) + "\nSend missing links, then tap Done."
    if state.get("bulk_conflicts"):
        return "Conflicting duplicate links mile:\n" + "\n".join(state["bulk_conflicts"][:15])
    errors = []
    for episode in sorted(links, key=lambda item: int(item)):
        available = set((links.get(episode) or {}).keys())
        missing = [quality for quality in expected if quality not in available]
        if missing:
            errors.append(f"Episode {episode}: missing " + ", ".join(missing))
    if errors:
        return "Incomplete episodes. Send the missing links, then tap Done:\n" + "\n".join(errors[:30])
    invalid = []
    for episode, qualities in links.items():
        for quality in expected:
            item = (qualities or {}).get(quality) or {}
            if not _valid_url(item.get("url")):
                invalid.append(f"Episode {episode}: {quality} link is missing or invalid")
    if invalid:
        return "Invalid episode links. Please resend these links:\n" + "\n".join(invalid[:30])
    return ""


def _bulk_process(tg, uid, state):
    validation_error = _bulk_validate_links(state)
    if validation_error:
        state["step"] = "bulk_collect"
        _persist_state(uid, state)
        _bulk_prompt(tg, uid, state, ready=True, notice=validation_error)
        return
    posts = copy.deepcopy(state.get("posts") or [])
    legacy_single_template = "bulk_button_post_index" not in state
    if legacy_single_template:
        posts = posts[:1]
    mapping = state.get("bulk_button_map") or {}
    links = state.get("bulk_links") or {}
    episodes = sorted((int(item) for item in links),)
    if not episodes:
        _bulk_prompt(tg, uid, state, ready=True, notice="No valid episode links found. Send links first.")
        return
    destinations = list(state.get("destinations") or [])
    if not destinations and state.get("destination_id"):
        destinations = [{"id": int(state["destination_id"]), "title": str(state["destination_id"])}]
    deliveries = state.setdefault("bulk_deliveries", {})
    sent_count = 0
    total = len(episodes) * len(destinations) * max(1, len(posts))

    for episode_index, episode in enumerate(episodes, 1):
        episode_key = str(episode)
        episode_links = links.get(episode_key) or {}
        # The episode key is the source of truth. Never use the loop ordinal:
        # if links begin at Episode 3, labeling them as Episode 1 misroutes content.
        quality_stage = 0

        for post_index, original_post in enumerate(posts):
            count_value = _bulk_episode_ordinal({"posts": [original_post]}, episode)
            if count_value is None:
                state["step"] = "bulk_paused"
                state["bulk_last_error"] = (
                    f"Episode {episode} does not match the count variable in Post {post_index + 1}. "
                    "No further posts were sent. Correct the template/source sequence and retry."
                )
                _persist_state(uid, state)
                tg("sendMessage", {
                    "chat_id": uid, "text": state["bulk_last_error"],
                    "reply_markup": {"inline_keyboard": [
                        [{"text": "Retry", "callback_data": "anime:bulk_retry"}],
                        [{"text": "Cancel", "callback_data": "anime:cancel"}],
                    ]},
                })
                return
            post = copy.deepcopy(original_post)
            button_post_index = 0 if legacy_single_template else state.get("bulk_button_post_index")
            if post_index == button_post_index:
                for quality, button_ref in mapping.items():
                    link = episode_links.get(quality) or {}
                    if not _set_button_url(post, button_ref, str(link.get("url") or "")):
                        state["step"] = "bulk_paused"
                        state["bulk_last_error"] = f"Post {post_index + 1} button mapping failed for {quality}."
                        _persist_state(uid, state)
                        tg("sendMessage", {"chat_id": uid, "text": state["bulk_last_error"], "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}], [{"text": "Cancel", "callback_data": "anime:cancel"}]]}})
                        return

            pending = []
            delivery_keys = {}
            for destination in destinations:
                destination_id = int(destination.get("id") or destination.get("chat_id") or 0)
                delivery_key = f"{destination_id}:{episode}" if legacy_single_template else f"{destination_id}:{episode}:{post_index}"
                if not deliveries.get(delivery_key):
                    pending.append(destination)
                    delivery_keys[destination_id] = delivery_key
            results = _send_destinations_in_order(tg, pending, post, count_value, quality_stage, uid=uid, state=state, part=f"{episode}:{post_index}")
            post_failed = False
            for destination, destination_id, result in results:
                delivery_key = delivery_keys[destination_id]
                if not result.get("ok"):
                    state["step"] = "bulk_paused"
                    state["bulk_last_error"] = (
                        f"Episode {episode}, Post {post_index + 1} → {destination.get('title') or destination_id} failed.\n"
                        + str(result.get("description") or "Telegram error")[:300]
                    )
                    state["bulk_progress"] = {
                        "episode": episode, "post_index": post_index,
                        "destination_id": destination_id, "sent": sent_count, "total": total,
                    }
                    _persist_state(uid, state)
                    post_failed = True
                    continue
                payload = result.get("result") or {}
                deliveries[delivery_key] = {
                    "message_id": int(payload.get("message_id") or 0),
                    "destination_id": destination_id,
                    "episode": episode,
                    "post_index": post_index,
                }
                sent_count += 1
                state["bulk_progress"] = {
                    "episode": episode, "post_index": post_index,
                    "destination_id": destination_id, "sent": sent_count, "total": total,
                }
                if not _persist_state(uid, state):
                    state["step"] = "bulk_paused"
                    state["bulk_last_error"] = (
                        "Delivery succeeded, but progress could not be saved to the database. "
                        "Processing was paused to prevent duplicate posts."
                    )
                    tg("sendMessage", {
                        "chat_id": uid, "text": state["bulk_last_error"] + "\nCheck the destination before retrying.",
                        "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}]]},
                    })
                    return
                _pin_confirmed(tg, uid, state, destination_id, deliveries[delivery_key]["message_id"])
            if post_failed:
                tg("sendMessage", {
                    "chat_id": uid, "text": "⏸ Bulk processing paused.\n\n" + state["bulk_last_error"] +
                    "\n\nRetry will skip posts already delivered and resume from the saved position.",
                    "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}], [{"text": "Cancel", "callback_data": "anime:cancel"}]]},
                })
                return

        # Delete only this episode's collected source messages after all destinations succeeded.
        deleted_episodes = state.setdefault("bulk_deleted_episodes", [])
        if episode not in deleted_episodes:
            source_ids = set()
            for record in episode_links.values():
                source_ids.update(int(mid) for mid in record.get("dm_message_ids") or [] if int(mid or 0))
            delete_failed = False
            # Delete only bot-owned private-DM copies after successful delivery.
            for message_id in sorted(source_ids):
                if not _delete(tg, uid, message_id):
                    delete_failed = True
            if delete_failed:
                state["step"] = "bulk_paused"
                state["bulk_last_error"] = f"Episode {episode} was delivered, but some source link messages could not be deleted. Retry will attempt cleanup again."
                _persist_state(uid, state)
                tg("sendMessage", {"chat_id": uid, "text": state["bulk_last_error"], "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}], [{"text": "Cancel", "callback_data": "anime:cancel"}]]}})
                return
            deleted_episodes.append(episode)
            if not _persist_state(uid, state):
                state["step"] = "bulk_paused"
                state["bulk_last_error"] = f"Episode {episode} was delivered, but source-cleanup progress could not be saved."
                tg("sendMessage", {"chat_id": uid, "text": state["bulk_last_error"] + "\nRetry after checking source messages.", "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}]]}})
                return
    _cleanup_prompt(tg, uid, state)
    with _BULK_TIMER_LOCK:
        timer = _BULK_TIMERS.pop(int(uid), None)
        if timer:
            timer.cancel()
    if _anime_queue_task_finished(tg, uid, state):
        return
    _delete_saved_state(uid)
    tg("sendMessage", {
        "chat_id": uid,
        "text": f"Bulk Anime complete.\nEpisodes: {len(episodes)}\nDestinations: {len(destinations)}\nPosts delivered: {len(deliveries)}",
    })


def _bulk_process_without_links(tg, uid, state):
    posts = copy.deepcopy(state.get("posts") or [])
    destinations = list(state.get("destinations") or [])
    if not destinations and state.get("destination_id"):
        destinations = [{"id": int(state["destination_id"]), "title": str(state["destination_id"])}]
    deliveries = state.setdefault("bulk_deliveries", {})
    total = len(posts) * len(destinations)
    sent = 0
    for post_index, post in enumerate(posts):
        pending = []
        keys = {}
        for destination in destinations:
            destination_id = int(destination.get("id") or destination.get("chat_id") or 0)
            key = f"{destination_id}:once:{post_index}"
            if not deliveries.get(key):
                pending.append(destination)
                keys[destination_id] = key
        results = _send_destinations_in_order(tg, pending, post, post_index + 1, 0, uid=uid, state=state, part=post_index)
        failed = False
        for destination, destination_id, result in results:
            key = keys[destination_id]
            if not result.get("ok"):
                state["step"] = "bulk_paused"
                state["bulk_last_error"] = f"Post {post_index + 1} → {destination.get('title') or destination_id} failed.\n" + str(result.get("description") or "Telegram error")[:300]
                state["bulk_no_links"] = True
                _persist_state(uid, state)
                failed = True
                continue
            payload = result.get("result") or {}
            deliveries[key] = {"message_id": int(payload.get("message_id") or 0), "destination_id": destination_id, "post_index": post_index}
            if not _persist_state(uid, state):
                state["step"] = "bulk_paused"
                state["bulk_last_error"] = "The post was delivered, but progress could not be saved. Processing was paused to prevent a duplicate."
                state["bulk_no_links"] = True
                _persist_state(uid, state)
                tg("sendMessage", {"chat_id": uid, "text": state["bulk_last_error"], "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}], [{"text": "Cancel", "callback_data": "anime:cancel"}]]}})
                return
            _pin_confirmed(tg, uid, state, destination_id, deliveries[key]["message_id"])
            sent += 1
        if failed:
            tg("sendMessage", {"chat_id": uid, "text": "⏸ Bulk delivery paused.\n\n" + state["bulk_last_error"], "reply_markup": {"inline_keyboard": [[{"text": "Retry", "callback_data": "anime:bulk_retry"}], [{"text": "Cancel", "callback_data": "anime:cancel"}]]}})
            return
    _cleanup_prompt(tg, uid, state)
    if _anime_queue_task_finished(tg, uid, state):
        return
    _delete_saved_state(uid)
    tg("sendMessage", {"chat_id": uid, "text": f"Bulk Anime complete.\nPosts saved: {len(posts)}\nDestinations: {len(destinations)}\nPosts delivered: {sent}/{total}", "reply_markup": {"remove_keyboard": True}})

def should_preserve_input(msg):
    """The core dispatcher must not auto-delete bulk link messages before delivery."""
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    if str(chat.get("type") or "") != "private" or not uid:
        return False
    state = _get_state(uid)
    return bool(state and state.get("step") == "bulk_collect")


def _send_mode_prompt(tg, uid, state):
    state["step"] = "auto_source"
    _persist_state(uid, state)
    return _send_prompt(
        tg, uid, state,
        "Automatic source mode: forward the FIRST and LAST message from the same chat for Range processing. Send direct (not forwarded) posts for automatic One-by-One processing; send up to 5, then Done."
    )


def _bulk_parse_message_link(msg, tg):
    value = str(msg.get("text") or msg.get("caption") or "").strip()
    match = re.search(
        r"(?:https?://)?(?:www\.)?t\.me/(?:c/(\d+)/(\d+)|([A-Za-z][A-Za-z0-9_]{3,})/(\d+))(?:\?[^\s]*)?",
        value, re.I,
    )
    if not match:
        return None, None
    if match.group(1):
        return int("-100" + match.group(1)), int(match.group(2))
    resolved = tg("getChat", {"chat_id": "@" + match.group(3)})
    if not resolved.get("ok"):
        return None, None
    return int((resolved.get("result") or {}).get("id") or 0), int(match.group(4))


def handle_group_message(msg, tg, admin_ids):
    # Bulk mode fetches the inclusive range with Telegram forwardMessages.
    # Avoid keeping a redundant live-capture copy of every source post.
    return False


def _bulk_range_report(state, first_id, last_id, forwarded_count, failed_count):
    links = state.get("bulk_links") or {}
    expected = list(state.get("bulk_expected_qualities") or [])
    start, step = _bulk_count_spec(state)
    episodes = sorted(int(key) for key in links if str(key).isdigit())
    last = max(episodes) if episodes else start - step
    expected_numbers = list(range(start, last + 1, step)) if last >= start else []
    present = set(episodes)
    complete, missing = [], []
    for episode in expected_numbers:
        available = set((links.get(str(episode)) or {}).keys())
        absent = [quality for quality in expected if quality not in available]
        if absent:
            missing.append((episode, absent))
        else:
            complete.append(episode)
    gaps = [number for number in expected_numbers if number not in present]
    issues = state.get("bulk_detection_issues") or []
    failures = state.get("bulk_forward_failures") or []
    skipped = state.get("bulk_skipped_before_start") or []
    lines = [
        f"Source message range: {first_id:,}–{last_id:,} ({last_id - first_id + 1:,} messages)",
        f"Configured first episode: {start} (count step {step})",
        f"Detected episode range: {start}–{last}" if episodes else f"Detected episode range: none (expected from {start})",
        f"Messages forwarded to DM: {forwarded_count:,}",
        f"Messages Telegram could not forward: {failed_count:,}",
        f"Unique episode/quality links mapped: {sum(len(items) for items in links.values()):,}",
        f"Complete episodes: {len(complete):,}",
        f"Missing qualities: {sum(len(items) for _, items in missing):,}",
        f"Missing episode numbers: {len(gaps):,}",
        f"Links skipped before configured start: {len(skipped):,}",
        f"Messages with unreadable/ambiguous metadata: {len(issues):,}",
    ]
    if missing:
        lines.append("Incomplete episodes: " + ", ".join(f"{ep} (missing {'/'.join(q)})" for ep, q in missing[:80]))
    if gaps:
        lines.append("Missing episode numbers: " + ", ".join(map(str, gaps[:80])))
    if skipped:
        lines.append("Skipped earlier episodes: " + ", ".join(str(item.get("episode")) for item in skipped[:80]))
    if issues:
        lines.append("Detection issue source message IDs:")
        for issue in issues[:80]:
            lines.append(f"• Message {issue.get('source_message_id') or 'unknown'}: {issue.get('reason') or 'Not mapped'}")
    if failures:
        lines.append("Telegram forwarding failures:")
        for item in failures[:80]:
            lines.append(f"• Message {item.get('source_message_id', 'unknown')}: {str(item.get('error') or 'Forward failed')[:120]}")
    if state.get("bulk_conflicts"):
        lines.append(f"Conflicting duplicate mappings: {len(state['bulk_conflicts'])}")
        lines.extend("• " + item for item in state["bulk_conflicts"][:30])
    lines.append("Original source-channel messages are never deleted; only processed DM copies are cleaned up.")
    return "\n".join(lines)

def _bulk_scan_source_range(tg, uid, state, first_id, last_id, source_chat_id):
    total = last_id - first_id + 1
    forwarded_count = 0
    failed_count = 0
    state.setdefault("bulk_forward_failures", [])

    for source_id in range(first_id, last_id + 1):
        scanned = source_id - first_id + 1
        with _LOCK:
            current = _get_state(uid)
            if current is not state or state.get("step") != "bulk_fetching":
                return

        try:
            result = telegram_limits.call(tg, "forwardMessage", {
                "chat_id": int(uid), "from_chat_id": int(source_chat_id),
                "message_id": source_id, "disable_notification": True,
            })
        except Exception as exc:
            result = {"ok": False, "description": f"{type(exc).__name__}: {exc}"}

        with _LOCK:
            current = _get_state(uid)
            if current is not state or state.get("step") != "bulk_fetching":
                return
            if not isinstance(result, dict) or not result.get("ok"):
                failed_count += 1
                error = str((result or {}).get("description") or "Telegram returned an invalid response.") if isinstance(result, dict) else "Invalid Telegram response"
                state["bulk_forward_failures"].append({
                    "source_message_id": source_id,
                    "error": error[:300],
                })
                print(f"ANIME BULK RANGE FORWARD ERROR chat={source_chat_id} message={source_id} result={result}", flush=True)
            else:
                forwarded = result.get("result") or {}
                if not isinstance(forwarded, dict):
                    failed_count += 1
                    state["bulk_forward_failures"].append({
                        "source_message_id": source_id,
                        "error": "Telegram returned no forwarded message object.",
                    })
                else:
                    forwarded_count += 1
                    mapped = _bulk_collect_link(forwarded, tg, uid, state, quiet=True, persist=False)
                    if not mapped:
                        forwarded_id = int(forwarded.get("message_id") or 0)
                        if forwarded_id:
                            _delete(tg, uid, forwarded_id)

            state["bulk_fetch_progress"] = {
                "forwarded": forwarded_count,
                "failed": failed_count,
                "scanned": scanned,
                "total": total,
                "mapped": sum(len(items) for items in (state.get("bulk_links") or {}).values()),
                "detection_issues": len(state.get("bulk_detection_issues") or []),
            }
            if scanned % 10 == 0 or source_id == last_id:
                _persist_state(uid, state)

    with _LOCK:
        current = _get_state(uid)
        if current is not state or state.get("step") != "bulk_fetching":
            return
        state["bulk_range_first_id"] = int(first_id)
        state["bulk_range_last_id"] = int(last_id)
        state["step"] = "bulk_collect"
        _persist_state(uid, state)
        report = _bulk_range_report(state, first_id, last_id, forwarded_count, failed_count)
        _bulk_prompt(tg, uid, state, ready=True, notice="Bulk range scan complete.\n\n" + report)


def _bulk_apply_source_range(tg, uid, state, first_id, last_id, source_chat_id=None):
    if last_id < first_id:
        _send_prompt(tg, uid, state, "The last message is earlier than the first message. Please forward the correct messages.")
        return False
    source_chat_id = int(source_chat_id or state.get("bulk_source_chat_id") or 0)
    if not source_chat_id:
        _send_prompt(tg, uid, state, "Forward the original first and last messages so the source chat can be verified.")
        return False
    total = last_id - first_id + 1
    if total > 10000:
        _send_prompt(tg, uid, state, "The selected range exceeds 10,000 messages. Choose a smaller range (maximum 10,000).")
        return False

    state["bulk_source_chat_id"] = source_chat_id
    state["bulk_links"] = {}
    state["bulk_conflicts"] = []
    state["bulk_detection_issues"] = []
    state["bulk_forward_failures"] = []
    state["bulk_link_count"] = 0
    state["step"] = "bulk_fetching"
    _persist_state(uid, state)
    _send_prompt(tg, uid, state, f"Range scan started: {total:,} messages. Each message will be forwarded to your DM so its caption and link can be detected. The scan runs in the background and will report complete rounds and missing links.")
    worker = threading.Thread(        target=_bulk_scan_source_range,
        args=(tg, int(uid), state, int(first_id), int(last_id), int(source_chat_id)),
        daemon=True,
        name=f"anime-range-{int(uid)}",
    )
    worker.start()
    return True


def _bulk_posts_prompt(tg, uid, state, notice=None):
    count = len(state.get("posts") or [])
    text = notice or (
        f"Bulk posts saved: {count}/5.\n"
        + (f"Send post {count + 1} of 5, or tap Done." if count < 5 else "Maximum 5 posts saved. Tap Done.")
    )
    result = tg("sendMessage", {
        "chat_id": int(uid),
        "text": text,
        "reply_markup": {
            "keyboard": [[{"text": "Done"}, {"text": "Cancel"}]],
            "resize_keyboard": True,
            "one_time_keyboard": False,
        },
    })
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid and mid not in state.setdefault("prompt_ids", []):
            state["prompt_ids"].append(mid)
    return result


def _bulk_finish_posts(tg, uid, state):
    posts = state.get("posts") or []
    if not posts:
        _bulk_posts_prompt(tg, uid, state, "Send at least one post first.")
        return
    button_posts = []
    button_map = {}
    errors = []
    for post_index, post in enumerate(posts):
        mapping, found_errors = _bulk_quality_buttons(post)
        detected_buttons = _buttons(post)
        if mapping or detected_buttons:
            button_posts.append(post_index)
            if mapping and len(mapping) != len(detected_buttons):
                errors.append(f"Post {post_index + 1}: every button label must be 480p/SD, 720p/HD, 1080p/FHD, or 4K/UHD.")
            if mapping:
                button_map = {key: dict(value, post_index=post_index) for key, value in mapping.items()}
        errors.extend(found_errors)
    if errors:
        _bulk_posts_prompt(tg, uid, state, "Button check failed:\n" + "\n".join(errors) + "\nYour posts are safe. Fix the buttons and send them again.")
        return
    if len(button_posts) > 1:
        _bulk_posts_prompt(tg, uid, state, "Only one post can contain buttons. Send all other posts without buttons.")
        return

    state["bulk_button_post_index"] = button_posts[0] if button_posts else None
    state["bulk_button_map"] = button_map
    state["bulk_expected_qualities"] = list(button_map.keys())
    state["bulk_links"] = {}
    state["bulk_conflicts"] = []
    state["bulk_link_count"] = 0
    state["bulk_deliveries"] = {}
    _cleanup_prompt(tg, uid, state)
    if not button_posts:
        state["step"] = "bulk_processing"
        if not _persist_state(uid, state):
            state["step"] = "bulk_posts"
            _bulk_posts_prompt(tg, uid, state, "Database save failed. Your posts are safe. Check MongoDB, then tap Done again.")
            return
        tg("sendMessage", {"chat_id": uid, "text": "No buttons were found in any post. Link collection will be skipped, and every saved post will be sent once to each destination.", "reply_markup": {"remove_keyboard": True}})
        _bulk_process_without_links(tg, uid, state)
        return
    state["step"] = "bulk_collect_group"
    state.pop("bulk_range_first_id", None)
    state.pop("bulk_range_last_id", None)
    state.pop("bulk_source_chat_id", None)
    if not _persist_state(uid, state):
        state["step"] = "bulk_posts"
        _bulk_posts_prompt(tg, uid, state, "Database save failed. Check MongoDB, then tap Done again.")
        return
    _send_prompt(
        tg, uid, state,
        "Bulk mode: send the FIRST link message from the source channel/group here (or paste its Telegram link). Then send the LAST link message. The links themselves identify the source chat; no separate chat selection is needed."
    )



def handle_callback(cq, tg, is_admin, admin_ids):
    data = str(cq.get("data") or "")
    # Accept the visible Small Caps label if a client/integration returns it
    # as callback data, while keeping the displayed label and canonical
    # callback_data unchanged.
    if not data.startswith(("anime:", "animeT:")) and _normalise_bulk_text(data) == "done":
        data = "anime:done"
    if not (data.startswith("anime:") or data.startswith("animeT:starter:") or data.startswith("animeT:queue:")):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    chat = (cq.get("message") or {}).get("chat") or {}
    cid = int(chat.get("id") or 0)
    mid = int((cq.get("message") or {}).get("message_id") or 0)
    with _LOCK:
        state = _get_state(uid)
        if uid not in admin_ids or not is_admin(uid) or str(chat.get("type") or "") != "private" or not state:
            return True
        expected = int(state.get("queue_control_panel_id") or _anime_process_message_id(state) or 0)
        if state.get("mt_reconnect") and not state.get("queue_recovery_pending"):
            expected = int(state.get("reconnect_panel_id") or expected)
        if state.get("animeT_process") and expected and mid and mid != expected:
            return True
        if data.startswith("anime:back:"):
            if data == "anime:back:" + str(state.get("step")):
                _setup_back(tg, uid, state)
            return True
        if data in {"animeT:queue:continue", "animeT:queue:missing"} and state.get("queue_recovery_pending"):
            pending = state.get("pending_send")
            review = bool(pending and pending.get("retry_at") is None)
            if review != (data == "animeT:queue:missing"):
                return True
            if review:
                state.pop("pending_send")
            state.pop("queue_recovery_pending", None)
            if not _persist_state(uid, state):
                tg("sendMessage", {"chat_id": uid, "text": "Could not save the recovery choice. The /anime queue remains unchanged; retry after checking MongoDB."})
                state["queue_recovery_pending"] = True
                if review:
                    state["pending_send"] = pending
                return True
            if state.get("queue_recovery_blocked"):
                _anime_queue_offer_recovery(
                    tg, uid, state,
                    "This active /anime task has no saved progress snapshot, so Continue is unavailable. Clear Queue only if you intend to discard all saved tasks.",
                )
                return True
            if state.get("queue_task_active"):
                if state.get("step") == "range_complete" and mid == _anime_process_message_id(state):
                    tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": mid,
                                                  "reply_markup": {"inline_keyboard": []}})
                # Support a controller created by an earlier installation.
                if state.get("queue_recovery_separate_panel"):
                    state["step"] = str(state.pop("queue_recovery_saved_step", "range_complete"))
                    state["queue_recovery_separate_panel"] = False
                    state["queue_control_panel_id"] = 0
                    report_mid = int(
                        state.get("animeT_status_message_id")
                        or state.get("animeT_details_message_id")
                        or state.get("range_panel_id")
                        or 0
                    )
                    state["prompt_ids"] = [report_mid] if report_mid else []
                    controller_mid = int((cq.get("message") or {}).get("message_id") or 0)
                    if controller_mid and controller_mid != report_mid:
                        _delete(tg, uid, controller_mid)
                    if not _persist_state(uid, state):
                        tg("sendMessage", {"chat_id": uid, "text": "Could not save the recovery choice. The /anime task and its completed report remain unchanged."})
                        return True
                return _anime_queue_recover_active(tg, uid, state)
            state.pop("queue_recovery_pending", None)
            return _anime_queue_start(tg, uid, state)
        if data == "animeT:queue:clear" and state.get("queue_recovery_pending"):
            if not _anime_queue_delete_starters(tg, uid):
                tg("sendMessage", {"chat_id": uid, "text": "Could not verify or remove saved starter references. The queue was not cleared; check MongoDB and retry."})
                return True
            if state.get("queue_task_active"):
                _animeT_delete_starters(tg, uid, state)
            if not _anime_queue_clear(uid):
                tg("sendMessage", {"chat_id": uid, "text": "MongoDB could not clear the /anime queue. Saved tasks were left in place."})
                return True
            panel_id = int(
                state.get("queue_control_panel_id")
                or state.get("animeT_status_message_id")
                or state.get("animeT_details_message_id")
                or 0
            )
            if panel_id and state.get("step") == "range_complete" and panel_id == _anime_process_message_id(state):
                tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": panel_id,
                                              "reply_markup": {"inline_keyboard": []}})
            elif panel_id:
                tg("editMessageText", {
                    "chat_id": uid,
                    "message_id": panel_id,
                    "text": "The saved /anime queue was cleared by the owner. No further queued processes will run.",
                    "reply_markup": {"inline_keyboard": []},
                })
            _ANIME_QUEUE_RUNNING.discard(uid)
            _ANIME_QUEUE_TOTALS.pop(uid, None)
            _ANIME_QUEUE_PANEL_IDS.pop(uid, None)
            _delete_saved_state(uid)
            return True
        if state.get("queue_recovery_pending"):
            return True
        if data == "animeT:queue:no-starters" and state.get("step") == "queue_confirm":
            panel_id = _next_process_panel(tg, uid, state)
            fresh = {
                "step": "animeT_starters", "mode": "single",
                "prompt_ids": [panel_id] if panel_id else [],
                "posts": [], "count": 0,
                "animeT_panel_id": panel_id,
                "animeT_process_message_id": panel_id,
                "anime_posts_panel_id": panel_id,
                "destinations": copy.deepcopy(state.get("destinations") or []),
                "destination_ids": list(state.get("destination_ids") or []),
                "destination_id": state.get("destination_id"),
                "queue_mode": True,
                "animeT_process": True,
                "animeT_starter_messages": [],
                "animeT_starters_configured": False,
            }
            _STATES[uid] = fresh
            _animeT_starters_finish(tg, uid, fresh, none=True)
            return True
        if data == "animeT:queue:start" and state.get("step") == "queue_confirm":
            synthetic = {
                "message_id": int(state.get("queue_control_panel_id") or mid),
                "from": {"id": uid},
                "chat": {"id": cid, "type": "private"},
                "text": "Start",
            }
            return handle_message(synthetic, tg, is_admin, admin_ids)
        if data in {"animeT:starter:none", "animeT:starter:continue"} and state.get("step") == "animeT_starters":
            if data == "animeT:starter:continue" and not state.get("animeT_starter_messages"):
                _animeT_starters_prompt(tg, uid, state, "Save at least one starter, or choose No Starters.")
                return True
            panel_id = int(state.get("animeT_panel_id") or mid)
            state["anime_posts_panel_id"] = panel_id
            state["prompt_ids"] = [panel_id] if panel_id else []
            _animeT_starters_finish(tg, uid, state, none=(data == "animeT:starter:none"))
            return True
        if data == "anime:auto:reconnect" and state.get("mt_reconnect") and state.get("step") == "auto_error":
            from features import owner_settings
            if not owner_settings.mt_ready():
                return _reconnect_prompt(tg, uid, state)
            state.update(step="auto_generating", mt_reconnect=False)
            if not _persist_state(uid, state):
                state.update(step="auto_error", mt_reconnect=True)
                return _reconnect_prompt(tg, uid, state)
            if not _anime_queue_recover_active(tg, uid, state):
                threading.Thread(target=_anime_auto_range_worker, args=(tg, uid, state,
                    state["auto_source_chat_id"], state["auto_source_first_id"], state["auto_source_last_id"]),
                    daemon=True).start()
            return True
        if data == "anime:auto:manual" and state.get("step") in {"auto_source_first", "auto_source_last", "auto_error"}:
            state.pop("auto_generated_links", None)
            state.pop("mt_reconnect", None)
            state.pop("auto_error", None)
            state["step"] = "links"
            _cleanup_prompt(tg, uid, state)
            _persist_state(uid, state)
            _ask_link(tg, uid, state)
            return True
        if data == "anime:mode:single" and state.get("step") == "mode":
            state["mode"] = "single"
            state["step"] = "posts"
            _persist_state(uid, state)
            _send_prompt(tg, uid, state, "Send/forward post 1 of 5. After each post, send the next post or tap Done to finish collecting.", done=True)
            return True
        if data == "anime:mode:bulk" and state.get("step") == "mode":
            state["mode"] = "bulk"
            state["step"] = "bulk_posts"
            state["posts"] = []
            _persist_state(uid, state)
            _bulk_posts_prompt(tg, uid, state, "Bulk mode: send up to 5 posts. Text, media, stickers, and posts without buttons are supported. Keep buttons in only one post. Tap Done when finished.")
            return True
        if data == "anime:bulk_done" and state.get("step") == "bulk_collect":
            error = _bulk_validate_links(state)
            if error:
                _bulk_prompt(tg, uid, state, ready=False, notice=error + "\n\nSend the missing links. The Done prompt will reappear after 1 second of inactivity.")
                return True
            if state.get("animeT_process") and state.get("queue_mode") and not state.get("queue_task_active"):
                return _anime_queue_save_task(tg, uid, state)
            state["step"] = "bulk_processing"
            _persist_state(uid, state)
            _bulk_process(tg, uid, state)
            return True
        if data in {"anime:rescan", "anime:bulk_rescan"}:
            bulk = data == "anime:bulk_rescan"
            panel = state.get("bulk_prompt_id" if bulk else "range_panel_id")
            if cid != uid or not mid or mid != panel or state.get("queue_recovery_pending"):
                return True
            source = _retry_source(state)
            if not source or state.get("step") != ("bulk_collect" if bulk else "range_incomplete"):
                return True
            chat_id, first, last, exact = source
            if bulk:
                _bulk_apply_source_range(tg, uid, state, first, last, chat_id)
                return True
            # Read only the saved link messages. Never regenerate files or replay starters.
            previous = dict(state)
            state.update(step="links_range_scanning", range_rescanning=True, range_manual_mode=False,
                         bulk_source_chat_id=chat_id, bulk_range_first_id=first, bulk_range_last_id=last,
                         range_exact_source_ids=exact)
            if not _persist_state(uid, state):
                state.clear()
                state.update(previous)
                _anime_range_panel(tg, uid, state, "Could not save the retry. No scan started.")
                return True
            tg("editMessageText", {"chat_id": uid, "message_id": mid, "text": "Rechecking this process's source links…",
                                   "reply_markup": {"inline_keyboard": []}})
            threading.Thread(target=_anime_links_range_worker,
                             args=(tg, uid, state, first, last, chat_id, exact, None),
                             daemon=True, name=f"anime-rescan-{uid}").start()
            return True
        if (data in {"anime:bulk_retry", "anime:retry", "anime:range_retry"} and state.get("pending_send")
                and state["step"] in {"bulk_paused", "paused_delivery"}):
            _ANIME_QUEUE_RUNNING.discard(uid)
            return _anime_queue_offer_recovery(tg, uid, state, "Resume the saved delivery from its last checkpoint.")
        if data == "anime:bulk_retry" and state.get("step") == "bulk_paused":
            state["step"] = "bulk_processing"
            _persist_state(uid, state)
            if state.get("bulk_no_links"):
                _bulk_process_without_links(tg, uid, state)
            else:
                _bulk_process(tg, uid, state)
            return True
        if data == "anime:range_manual" and state.get("step") == "range_incomplete":
            state["range_manual_mode"] = True
            _persist_state(uid, state)
            _anime_range_panel(
                tg,
                uid,
                state,
                "Manual entry enabled. Send one File Bot URL at a time; include episode/quality labels when available. With a {count} template, bare URLs fill the next episode and quality in order.",
            )
            return True
        if data == "anime:range_manual_done" and state.get("step") == "range_incomplete":
            if not state.get("range_manual_mode"):
                return True
            if not state.get("range_episode_links"):
                _anime_range_panel(tg, uid, state, "No links are mapped yet. Send at least one valid File Bot URL before finishing manual entry.")
                return True
            state["range_manual_skipped_scan_issues"] = {
                "failed_ids": list(state.get("range_scan_failed_ids") or []),
                "issues": list(state.get("range_scan_issues") or []),
            }
            state["range_scan_failed_ids"] = []
            state["range_scan_issues"] = []
            report, episodes, complete, missing = _anime_range_report_text(state)
            if not complete:
                _persist_state(uid, state)
                _anime_range_panel(
                    tg,
                    uid,
                    state,
                    "Manual links are not complete yet. Add the listed missing episode/quality links before finishing.",
                )
                return True
            state["range_complete_episodes"] = episodes
            state["range_processing"] = False
            state["step"] = "range_ready"
            if not _persist_state(uid, state):
                state["step"] = "range_incomplete"
                state["range_scan_failed_ids"] = state["range_manual_skipped_scan_issues"]["failed_ids"]
                state["range_scan_issues"] = state["range_manual_skipped_scan_issues"]["issues"]
                _anime_range_panel(tg, uid, state, "MongoDB could not save the manual mapping. The saved process is unchanged; retry after checking the database.")
                return True
            _anime_range_panel(tg, uid, state, "Manual links validated. Tap Done to continue with the mapped episodes.")
            return True
        if data == "anime:range_skip" and state.get("step") == "range_incomplete" and state.get("queue_task_active"):
            state["step"] = "range_skip_confirm"
            _persist_state(uid, state)
            _anime_process_panel_edit(
                tg,
                uid,
                state,
                "Skip this AnimeT process?\n\nIts current delivery has not started. The process will be marked skipped and the next saved process will continue.",
                {"inline_keyboard": [
                    [{"text": "Confirm Skip", "callback_data": "anime:range_skip_confirm"}],
                    [{"text": "Continue Adding Links", "callback_data": "anime:range_skip_cancel"}],
                ]},
            )
            return True
        if data == "anime:range_skip_cancel" and state.get("step") == "range_skip_confirm":
            state["step"] = "range_incomplete"
            _persist_state(uid, state)
            _anime_range_panel(tg, uid, state, "Skip cancelled. The process and its saved link data are unchanged.")
            return True
        if data == "anime:range_skip_confirm" and state.get("step") == "range_skip_confirm" and state.get("queue_task_active"):
            process_number = int(state.get("animeT_process_number") or 1)
            if not _anime_process_panel_edit(
                tg,
                uid,
                state,
                _anime_process_details_text(state, process_number, "Skipped")
                + "\n\nThis process was explicitly skipped before delivery. No posts from it were sent.",
            ):
                return True
            _anime_queue_task_finished(tg, uid, state)
            return True
        if data == "anime:range_done" and state.get("step") == "range_ready":
            if state.get("animeT_process") and state.get("queue_task_active"):
                state["range_delivery_cursor"] = 0
                state["range_processing"] = True
                state["step"] = "range_processing"
                _persist_state(uid, state)
                return _anime_range_delivery_worker(tg, int(uid), state, state.get("range_complete_episodes"), False)
            state["range_delivery_cursor"]=0
            state["range_processing"]=True
            state["step"]="range_processing"
            _persist_state(uid,state)
            panel_id=int(state.get("range_panel_id") or mid)
            if panel_id:
                tg("editMessageText",{"chat_id":uid,"message_id":panel_id,"text":"Anime Range delivery starting. Progress will update in this panel."})
            threading.Thread(target=_anime_range_delivery_worker,args=(tg,int(uid),state,state.get("range_complete_episodes"),False),
                daemon=True,name=f"anime-range-delivery-{int(uid)}").start()
            return True
        if data == "anime:range_retry" and state.get("step") == "paused_delivery":
            state["range_processing"]=True
            state["step"]="range_processing"
            _persist_state(uid,state)
            panel_id=int(state.get("range_panel_id") or mid)
            if panel_id:
                tg("editMessageText",{"chat_id":uid,"message_id":panel_id,"text":"Retrying the failed Anime delivery from the saved position."})
            threading.Thread(target=_anime_range_delivery_worker,args=(tg,int(uid),state,state.get("range_complete_episodes"),True),
                daemon=True,name=f"anime-range-retry-{int(uid)}").start()
            return True
        if data == "anime:retry" and state.get("step") == "paused_delivery":
            state["step"] = "links"
            _persist_state(uid, state)
            _send_round(tg, uid, state)
            return True
        if data == "anime:quality_mode:batch" and state.get("step") == "quality_mode":
            state["quality_mode"] = "batch"
            _cleanup_prompt(tg, uid, state)
            if int(state.get("quality_start") or 0) == 3:
                state["quality_shift"] = 0
                count_error = _prepare_links(state)
                if count_error:
                    _delete_saved_state(uid)
                    tg("sendMessage", {"chat_id": uid, "text": count_error})
                    return True
                _persist_state(uid, state)
                if not state.get("button_refs"):
                    return _animeT_setup_complete(tg, uid, state)
                else:
                    _ask_links_or_auto(tg, uid, state)
            else:
                state["step"] = "quality_shift"
                _persist_state(uid, state)
                _send_prompt(tg, uid, state, "Batch mode: after how many successfully processed posts should quality shift to the next level? Enter a positive whole number. Example: 5.")
            return True
        if data == "anime:quality_mode:multiple" and state.get("step") == "quality_mode":
            state["quality_mode"] = "multiple"
            _cleanup_prompt(tg, uid, state)
            state["step"] = "quality_final"
            _persist_state(uid, state)
            _send_quality_final_prompt(tg, uid, state)
            return True
        if data.startswith("anime:quality_final:") and state.get("step") == "quality_final":
            try:
                final_stage = int(data.rsplit(":", 1)[1])
                start_stage = max(0, min(3, int(state.get("quality_start") or 0)))
                if final_stage < start_stage or final_stage > 3:
                    raise ValueError()
            except ValueError:
                return True
            state["quality_final"] = final_stage
            state["quality_shift"] = 1
            state["quality_count"] = 0
            count_error = _prepare_links(state)
            if count_error:
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": count_error})
                return True
            _cleanup_prompt(tg, uid, state)
            _persist_state(uid, state)
            if not state.get("button_refs"):
                return _animeT_setup_complete(tg, uid, state)
            else:
                _ask_links_or_auto(tg, uid, state)
            return True
        if data.startswith("anime:quality:") and state.get("step") == "quality_start":
            try:
                start_stage = int(data.rsplit(":", 1)[1])
                if start_stage not in (0, 1, 2, 3):
                    raise ValueError()
            except ValueError:
                return True
            state["quality_start"] = start_stage
            state["quality_count"] = 0
            state["step"] = "quality_mode"
            _persist_state(uid, state)
            _cleanup_prompt(tg, uid, state)
            _send_quality_mode_prompt(tg, uid, state)
            return True
        if data == "anime:cancel":
            _anime_queue_delete_starters(tg, uid)
            queue_cleared = (
                not (state.get("queue_mode") or state.get("queue_task_active"))
                or _anime_queue_clear(uid)
            )
            _ANIME_QUEUE_RUNNING.discard(uid)
            _ANIME_QUEUE_TOTALS.pop(uid, None)
            _ANIME_QUEUE_PANEL_IDS.pop(uid, None)
            _animeT_delete_starters(tg, uid, state)
            range_panel_id=int(state.get("range_panel_id") or 0)
            if range_panel_id:
                try: tg("editMessageText",{"chat_id":uid,"message_id":range_panel_id,"text":"Anime Range process cancelled."})
                except Exception: pass
            _cleanup_prompt(tg, uid, state)
            _delete_saved_state(uid)
            text = (
                "Anime process cancelled."
                if queue_cleared
                else "Anime process cancelled, but MongoDB could not clear the saved /anime queue. Its tasks remain saved; check the database before retrying."
            )
            tg("sendMessage", {"chat_id": uid, "text": text})
            return True
        if data == "anime:done":
            if state.get("step") != "posts" or not state.get("posts"):
                return True
            _cleanup_prompt(tg, uid, state)
            if any(re.search(r"\{\s*(?:full\s*)?qualityd?\s*\}", str(p.get("text") or "") + str(p.get("caption") or ""), re.I) for p in state.get("posts") or []):
                state["step"] = "quality_start"
                _persist_state(uid, state)
                _send_quality_prompt(tg, uid, state)
                return True
            state["quality_shift"] = 0
            state["quality_count"] = 0
            count_error = _prepare_links(state)
            if count_error:
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": count_error + "\n\nAnime setup cancelled without sending any posts. Run /anime again and correct the count variable."})
                return True
            _persist_state(uid, state)
            if not state.get("button_refs"):
                return _animeT_setup_complete(tg, uid, state)
            else:
                _ask_links_or_auto(tg, uid, state)
            return True
    return True


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    normalized_text = _normalise_bulk_text(text)
    command = normalized_text.split(maxsplit=1)[0].split("@", 1)[0] if normalized_text.startswith("/") else ""
    with _LOCK:
        state = _get_state(uid)
        # Restore queued AnimeT task snapshots from Mongo after a process restart.
        # Migrate any persisted pre-fixed-destination session so it cannot
        # continue showing the retired destination picker after an upgrade.
        if state and state.get("step") == "destination" and not command and normalized_text not in {"cancel", "back"}:
            if not _FIXED_DESTINATIONS:
                _delete(tg, cid, mid)
                tg("sendMessage", {"chat_id": uid, "text": "Set the delivery chat in /anime_settings, then retry /anime."})
                return True
            fixed_destinations = []
            bot_id = None
            for destination_id in _FIXED_DESTINATIONS:
                valid, error, chat_data, bot_id = _validate_target(tg, destination_id, bot_id)
                if not valid:
                    _cleanup_prompt(tg, uid, state, mid)
                    _delete_saved_state(uid)
                    tg("sendMessage", {
                        "chat_id": uid,                        "text": "Configured destination {} permission check failed: {}. Add the bot as an admin, then run /anime again.".format(destination_id, error),
                    })
                    return True
                fixed_destinations.append({
                    "id": int(destination_id),
                    "title": str(chat_data.get("title") or chat_data.get("username") or "Configured Destination"),
                })
            state["destinations"] = fixed_destinations
            state["destination_ids"] = list(_FIXED_DESTINATIONS)
            state["destination_id"] = _FIXED_DESTINATIONS[0]
            state["step"] = "mode"
            _cleanup_prompt(tg, uid, state, mid)
            _send_mode_prompt(tg, uid, state)
            return True
        if command == "/anime":
            if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
                return True
            queue_mode = True
            prior_state = state
            if queue_mode:
                if prior_state and prior_state.get("queue_recovery_pending"):
                    tg("sendMessage", {"chat_id": uid, "text": "Use the recovery controls on the saved Anime task to continue."})
                    _delete(tg, cid, mid)
                    return True
                recovered_count = _anime_queue_count(uid)
                if recovered_count is None:
                    tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. /anime was not started; check MongoDB and retry."})
                    return True
                if prior_state and prior_state.get("queue_task_active"):
                    if uid in _ANIME_QUEUE_RUNNING:
                        tg("sendMessage", {"chat_id": uid, "text": "An /anime process is already running. Its database checkpoint and queue were left unchanged."})
                    else:
                        _anime_queue_offer_recovery(
                            tg,
                            uid,
                            prior_state,
                            "A saved /anime process is waiting to resume. Choose Continue to use its MongoDB checkpoint or Clear Queue to discard all saved processes.",
                        )
                    _delete(tg, cid, mid)
                    return True
                if recovered_count:
                    queue_collection = _anime_queue_collection()
                    try:
                        queue_record = (
                            queue_collection.find_one({"_id": str(uid)}) or {}
                            if queue_collection is not None else {}
                        )
                    except Exception as exc:
                        print(f"ANIME QUEUE COMMAND RECOVERY READ ERROR uid={uid}: {exc}", flush=True)
                        tg("sendMessage", {"chat_id": uid, "text": "MongoDB could not verify the saved /anime process. The queue was left unchanged; check MongoDB and retry."})
                        return True
                    if queue_record.get("running") and queue_record.get("active_task_id"):
                        blocked_state = {
                            "step": "queue_confirm",
                            "queue_mode": True,
                            "animeT_process": True,
                            "queue_recovery_blocked": True,
                            "queue_recovery_prompt_in_task_panel": False,
                            "prompt_ids": [],
                            "queue_control_panel_id": 0,
                        }
                        _STATES[uid] = blocked_state
                        _anime_queue_offer_recovery(
                            tg, uid, blocked_state,
                            "An active /anime task has no recoverable progress snapshot. It was not replayed to avoid duplicate posts. Clear Queue only if you intend to discard the saved tasks.",
                        )
                        _delete(tg, cid, mid)
                        return True
                    recovered_head = _anime_queue_peek(uid)
                    if recovered_head is None:
                        tg("sendMessage", {"chat_id": uid, "text": "MongoDB could not load the first saved /anime process. The queue is unchanged; check MongoDB and retry."})
                        return True
                    # Reopening via a command needs a fresh reply before old IDs retire.
                    restored_panel_id = 0
                    restored_state = {
                        "step": "queue_confirm",
                        "mode": "single",
                        "prompt_ids": [restored_panel_id] if restored_panel_id else [],
                        "animeT_panel_id": restored_panel_id,
                        "queue_mode": True,
                        "animeT_process": True,
                        "destinations": copy.deepcopy(recovered_head.get("destinations") or []),
                        "destination_ids": list(recovered_head.get("destination_ids") or []),
                        "destination_id": recovered_head.get("destination_id"),
                    }
                    _STATES[uid] = restored_state
                    _persist_state(uid, restored_state)
                    _anime_queue_prompt(
                        tg, uid, restored_state,
                        "Recovered {} saved /anime processes in their original order. Send the next process starter message, or tap Start to resume.".format(recovered_count),
                    )
                    _delete(tg, cid, mid)
                    return True
                if not _anime_queue_clear(uid):
                    tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. /anime was not started; check MongoDB and retry."})
                    return True
                _ANIME_QUEUE_RUNNING.discard(uid)
                _ANIME_QUEUE_TOTALS.pop(uid, None)
                _ANIME_QUEUE_PANEL_IDS.pop(uid, None)
            state = {
                "step": "animeT_starters" if queue_mode else "posts", "mode": "single", "prompt_ids": [], "posts": [], "count": 0,
                "destinations": [{"id": int(destination_id), "title": str(destination_id)} for destination_id in _FIXED_DESTINATIONS],
                "destination_ids": list(_FIXED_DESTINATIONS),
                "destination_id": _FIXED_DESTINATIONS[0] if _FIXED_DESTINATIONS else 0,
                "queue_mode": queue_mode,
                "animeT_process": bool(queue_mode),
                "animeT_starter_messages": [],
                "animeT_starters_configured": False,
            }
            _STATES[uid] = state
            _persist_state(uid, state)
            # Show the fresh panel first; then remove the invoking command and
            # stale prompts from the previous Anime session.
            if queue_mode:
                _animeT_starters_prompt(tg, uid, state, "AnimeT Process 1 of 100: save starter messages first (up to 20), then continue to Anime posts.")
            else:
                _send_prompt(tg, uid, state, "0 Messages saved. Send next post, or tap Done.", done=True)
            _delete(tg, cid, mid)
            if prior_state:
                for old_mid in list(prior_state.get("prompt_ids") or []):
                    if old_mid not in state.get("prompt_ids", []):
                        _delete(tg, uid, old_mid)
            checked_destinations = []
            bot_id = None
            for destination_id in _FIXED_DESTINATIONS:
                valid, error, chat_data, bot_id = _validate_target(tg, destination_id, bot_id)
                if not valid:
                    _delete_saved_state(uid)
                    tg("sendMessage", {"chat_id": uid, "text": "Configured destination {} permission check failed: {}. Add the bot as an admin, then run /anime again.".format(destination_id, error)})
                    return True
                checked_destinations.append({"id": int(destination_id), "title": str(chat_data.get("title") or chat_data.get("username") or destination_id)})
            state["destinations"] = checked_destinations
            state["destination_ids"] = list(_FIXED_DESTINATIONS)
            if checked_destinations:
                state["destination_id"] = int(checked_destinations[0]["id"])
            _persist_state(uid, state)
            return True
        if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
            return False
        if not state:
            if command == "/cancel" and not msg.get("superseding_workflow") and _anime_queue_count(uid):
                _anime_queue_delete_starters(tg, uid)
                return _anime_queue_clear(uid)
            return False
        if command == "/cancel":
            if msg.get("superseding_workflow"):
                if uid in _ANIME_QUEUE_RUNNING:
                    return True
                _cleanup_prompt(tg, uid, state, mid)
                _delete_saved_state(uid)
                return True
            _anime_queue_delete_starters(tg, uid)
            queue_cleared = (
                not (state.get("queue_mode") or state.get("queue_task_active"))
                or _anime_queue_clear(uid)
            )
            _ANIME_QUEUE_RUNNING.discard(uid)
            _ANIME_QUEUE_TOTALS.pop(uid, None)
            _ANIME_QUEUE_PANEL_IDS.pop(uid, None)
            # Cancellation must clean up the original starter DMs for both the
            # active process and every queued process, just like the inline
            # cancellation callback. Keep the details/report messages intact.
            _animeT_delete_starters(tg, uid, state)
            _cleanup_prompt(tg, uid, state, mid)
            _delete_saved_state(uid)
            text = (
                "Anime process cancelled."
                if queue_cleared
                else "Anime process cancelled, but MongoDB could not clear the saved /anime queue. Its tasks remain saved; check the database before retrying."
            )
            tg("sendMessage", {"chat_id": uid, "text": text, "reply_markup": {"remove_keyboard": True}})
            return True
        if command:
            if state.get("queue_recovery_pending"):
                _delete(tg, cid, mid)
                return False
            _cleanup_prompt(tg, uid, state)
            _delete_saved_state(uid)
            return False
        if state.get("step") == "queue_confirm":
            if state.get("queue_recovery_pending"):
                _delete(tg, uid, mid)
                return True
            choice = normalized_text
            if state.get("queue_recovery_blocked"):
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "This active /anime task has no recoverable progress snapshot. It was not replayed to avoid duplicate posts; use /cancel to discard the saved queue.",
                })
                _delete(tg, uid, mid)
                return True
            if choice in {"start", "done"}:
                _anime_queue_start(tg, uid, state)
                if mid != state.get("queue_control_panel_id"):
                    _delete(tg, uid, mid)
                return True
            if command:
                return False
            queue_count = _anime_queue_count(uid)
            if queue_count is None:
                tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. The saved processes were not changed; check MongoDB and retry."})
                return True
            if queue_count >= 100:
                _anime_queue_prompt(tg, uid, state, "Maximum 100 Anime processes saved. Tap Start to run the queue.")
                _delete(tg, uid, mid)
                return True
            panel_id = _next_process_panel(tg, uid, state)
            fresh = {
                "step": "animeT_starters", "mode": "single", "prompt_ids": [], "posts": [], "count": 0,
                "animeT_panel_id": panel_id,
                "animeT_process_message_id": panel_id,
                "destinations": copy.deepcopy(state.get("destinations") or []),
                "destination_ids": list(state.get("destination_ids") or []),
                "destination_id": state.get("destination_id"),
                "queue_mode": True,
                "animeT_process": True,
                "animeT_starter_messages": [],
                "animeT_starters_configured": False,
            }
            _STATES[uid] = fresh
            _animeT_starters_prompt(
                tg, uid, fresh,
                "AnimeT Process {} of 100: saving this message as the first starter. Send more starters or continue to Anime posts.".format(queue_count + 1),
            )
            return handle_message(msg, tg, is_admin, admin_ids)
        if state.get("step") == "auto_source":
            linked_chat, linked_mid = _forward_source(msg)
            if linked_chat and linked_mid:
                ok, error = _bot_is_admin(tg, int(linked_chat))
                if not ok:
                    _send_prompt(tg, uid, state, error + "\nForward the first source message again after fixing permissions.")
                    _delete(tg, uid, mid)
                    return True
                state["mode"] = "bulk"
                state["step"] = "bulk_range_last"
                state["bulk_source_chat_id"] = int(linked_chat)
                state["bulk_range_first_id"] = int(linked_mid)
                _persist_state(uid, state)
                _cleanup_prompt(tg, uid, state, mid)
                _send_prompt(tg, uid, state, "FIRST source message saved. Now forward the LAST message from that same chat to process the range.")
                return True
            state["mode"] = "single"
            state["step"] = "posts"
            state["posts"] = []
            post = copy.deepcopy(msg)
            for key in ("message_id", "chat", "from", "forward_origin", "forward_from_chat", "forward_from_message_id"):
                post.pop(key, None)
            _preserve_saved_button_labels(post)
            state["posts"].append(post)
            if not _persist_state(uid, state):
                state["posts"].pop()
                _send_prompt(tg, uid, state, "Database save failed. Your original message was kept; send it again.")
                return True
            _cleanup_prompt(tg, uid, state)
            _delete(tg, uid, mid)
            _send_prompt(tg, uid, state, "Post 1 saved. Send next direct post, or tap Done.", done=True)
            return True
        if state.get("step") == "destination":
            try:
                shared = _destination_picker.selection(tg, uid, state, msg)
            except ValueError as exc:
                tg("sendMessage", {"chat_id": uid, "text": str(exc)})
                return True
            req = state.get("request_ids") or {}
            if normalized_text in {"cancel", "back"}:
                _cleanup_prompt(tg, uid, state, mid)
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": "Anime process cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            if normalized_text == "confirm":
                if not state.get("destinations"):
                    _show_destination_picker(tg, uid, state, "Please select at least one destination first.", mid)
                    return True
                if not _destination_picker.dismiss(tg, uid, state):
                    return True
                state["destination_ids"] = [int(item["id"]) for item in state["destinations"]]
                state["destination_id"] = int(state["destination_ids"][0])
                state["step"] = "posts"
                _persist_state(uid, state)
                _cleanup_prompt(tg, uid, state, mid)
                _send_mode_prompt(tg, uid, state)
                return True
            if not shared or int(shared.get("request_id") or 0) not in {int(req.get("channel") or -1), int(req.get("group") or -1)}:
                return True
            try:
                destination = int(shared.get("chat_id") or 0)
            except (TypeError, ValueError):
                destination = 0
            if not destination:
                _show_destination_picker(tg, uid, state, "Invalid destination. Select it again.", mid)
                return True
            if any(int(item.get("id") or 0) == destination for item in state.get("destinations") or []):
                _show_destination_picker(tg, uid, state, "Destination already added. Select another or tap Confirm.", mid)
                return True
            if len(state.get("destinations") or []) >= 10:
                _show_destination_picker(tg, uid, state, "Maximum 10 destinations. Tap Confirm to continue.", mid)
                return True
            ok, error, chat_data, bot_id = _validate_target(tg, destination, state.get("bot_id"))
            if not ok:
                _show_destination_picker(tg, uid, state, error + "\nChoose destination again. Bot must be administrator.", mid)
                return True
            if bot_id:
                state["bot_id"] = bot_id
            title = str(chat_data.get("title") or chat_data.get("username") or destination)
            state.setdefault("destinations", []).append({"id": destination, "title": title})
            state["destination_ids"] = [int(item["id"]) for item in state["destinations"]]
            _show_destination_picker(tg, uid, state, f"Added destination: {title}. Select more or tap Confirm. ({len(state['destinations'])}/10)", mid)
            return True
        if state.get("step") == "quality_start":
            _send_quality_prompt(tg, uid, state)
            return True
        if state.get("step") == "quality_shift":
            try:
                shift = int(text)
                if shift <= 0:
                    raise ValueError()
            except (TypeError, ValueError):
                _send_prompt(tg, uid, state, "Please enter a positive whole number. Example: 10.")
                _delete(tg, cid, mid)
                return True
            state["quality_shift"] = shift
            state["quality_count"] = 0
            count_error = _prepare_links(state)
            if count_error:
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": count_error})
                return True
            _persist_state(uid, state)
            _cleanup_prompt(tg, uid, state, mid)
            if not state.get("button_refs"):
                return _animeT_setup_complete(tg, uid, state)
            else:
                _ask_links_or_auto(tg, uid, state)
            return True
        if state.get("step") == "bulk_source":
            # Migrate sessions created before the direct-link bulk range picker.
            # The source chat is now inferred from the FIRST/LAST message links.
            state["step"] = "bulk_collect_group"
            state.pop("bulk_source_chat_id", None)
            state.pop("bulk_source_request_base", None)
            state.pop("bulk_range_first_id", None)
            state.pop("bulk_range_last_id", None)
            _persist_state(uid, state)
            _cleanup_prompt(tg, uid, state, mid)
            _destination_picker.dismiss(tg, uid, state)
            _send_prompt(
                tg, uid, state,
                "Bulk mode has been updated. Send the FIRST link message from the source channel/group here (or paste its Telegram link), then send the LAST link message. The links identify the source chat; no separate chat selection is needed."
            )
            return True
        if state.get("step") == "bulk_collect_group":
            if normalized_text in {"cancel", "back"}:
                _cleanup_prompt(tg, uid, state, mid)
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": "Anime process cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            linked_chat, linked_mid = _forward_source(msg)
            if not linked_chat or not linked_mid:
                linked_chat, linked_mid = _bulk_parse_message_link(msg, tg)
            if not linked_chat or not linked_mid:
                _send_prompt(tg, uid, state, "Forward the original FIRST message, then forward the LAST message.")
                _delete(tg, uid, mid)
                return True
            ok, error = _bot_is_admin(tg, int(linked_chat))
            if not ok:
                _send_prompt(tg, uid, state, error + "\nBot must be an administrator in the source chat. Send the FIRST link again after fixing permissions.")
                _delete(tg, uid, mid)
                return True
            state["bulk_source_chat_id"] = int(linked_chat)
            state["bulk_range_first_id"] = int(linked_mid)
            state["step"] = "bulk_range_last"
            _persist_state(uid, state)
            _delete(tg, uid, mid)
            _send_prompt(tg, uid, state, "The FIRST message has been saved. Now forward the LAST message from the same chat.")
            return True
        if state.get("step") == "bulk_range_last":
            linked_chat, linked_mid = _forward_source(msg)
            if not linked_chat or not linked_mid:
                linked_chat, linked_mid = _bulk_parse_message_link(msg, tg)
            if not linked_chat or not linked_mid or int(linked_chat) != int(state.get("bulk_source_chat_id") or 0):
                _send_prompt(tg, uid, state, "The LAST message must be an original forward from the same source chat. Please forward the correct message.")
                _delete(tg, uid, mid)
                return True
            _delete(tg, uid, mid)
            _bulk_apply_source_range(
                tg, uid, state,
                int(state.get("bulk_range_first_id") or 0),
                int(linked_mid),
                source_chat_id=int(linked_chat),
            )
            return True
        if state.get("step") == "bulk_posts":
            if normalized_text == "done":
                _cleanup_prompt(tg, uid, state, mid)
                _bulk_finish_posts(tg, uid, state)
                return True
            if normalized_text in {"cancel", "back"}:
                _cleanup_prompt(tg, uid, state, mid)
                _delete_saved_state(uid)
                tg("sendMessage", {"chat_id": uid, "text": "Anime process cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            if len(state.get("posts") or []) >= _MAX_POSTS:
                _delete(tg, uid, mid)
                _bulk_posts_prompt(tg, uid, state, "The maximum of 5 posts has been saved. Tap Done.")
                return True
            post = copy.deepcopy(msg)
            for key in ("message_id", "chat", "from", "forward_origin", "forward_from_chat", "forward_from_message_id"):
                post.pop(key, None)
            _preserve_saved_button_labels(post)
            state.setdefault("posts", []).append(post)
            if not _persist_state(uid, state):
                state["posts"].pop()
                _bulk_posts_prompt(tg, uid, state, "Database save failed. Your original message is safe. Check MongoDB, then send it again.")
                return True
            _delete(tg, uid, mid)
            _bulk_posts_prompt(tg, uid, state)
            return True
        if state.get("step") == "bulk_collect":
            if normalized_text == "done":
                _delete(tg, uid, mid)
                return handle_callback({
                    "data": "anime:bulk_done",
                    "from": msg.get("from") or {},
                    "message": {
                        "chat": {"id": cid, "type": "private"},
                        "message_id": int(state.get("bulk_prompt_id") or 0),
                    },
                }, tg, is_admin, admin_ids)
            return _bulk_collect_link(msg, tg, uid, state)
        if state.get("step") == "animeT_starters":
            starters = state.setdefault("animeT_starter_messages", [])
            if normalized_text in {"continue", "next", "next to posts", "done"}:
                _delete(tg, uid, mid)
                _cleanup_prompt(tg, uid, state)
                _animeT_starters_finish(tg, uid, state, none=False)
                return True
            if normalized_text in {"none", "/none"}:
                _delete(tg, uid, mid)
                _cleanup_prompt(tg, uid, state)
                _animeT_starters_finish(tg, uid, state, none=True)
                return True
            if len(starters) >= 20:
                _animeT_starters_prompt(tg, uid, state, "Maximum 20 starter messages saved. Tap Done.")
                _delete(tg, uid, mid)
                return True
            # Save full message payload in MongoDB before removing the DM original.
            starter_content = _animeT_starter_content(msg)
            if starter_content is None:
                _animeT_starters_prompt(tg, uid, state, "This message type cannot be saved for resend. Original kept in DM; send text or supported media.")
                return True
            starter = {'chat_id': int(uid), 'message_id': int(mid), 'content': starter_content, 'original_deleted': False}
            starters.append(starter)
            if not _persist_state(uid, state):
                starters.pop()
                _animeT_starters_prompt(tg, uid, state, 'Database save failed; your starter remains in DM and was not registered.')
                return True
            if _delete(tg, uid, mid):
                starter["original_deleted"] = True
                _persist_state(uid, state)
                _animeT_starters_prompt(tg, uid, state, 'Starter saved to database and original DM message deleted.')
            else:
                _animeT_starters_prompt(tg, uid, state, 'Starter saved to database, but Telegram could not delete the original. It was kept safely.')
            return True
        if state.get("step") == "posts":
            if normalized_text == "done":
                _delete(tg, uid, mid)
                return handle_callback({
                    "data": "anime:done",
                    "from": msg.get("from") or {},
                    "message": {
                        "chat": {"id": cid, "type": "private"},
                        "message_id": int(state.get("animeT_panel_id") or state.get("anime_posts_panel_id") or 0),
                    },
                }, tg, is_admin, admin_ids)
            if len(state["posts"]) >= _MAX_POSTS:
                _delete(tg, uid, mid)
                _send_prompt(tg, uid, state, "5 Messages saved. Tap Done to continue.", done=True, done_cancel=False)
                return True
            # Save message fields in MongoDB before deleting the incoming DM message.
            post = copy.deepcopy(msg)
            post.pop("message_id", None)
            post.pop("chat", None)
            post.pop("from", None)
            post.pop("forward_origin", None)
            post.pop("forward_from_chat", None)
            post.pop("forward_from_message_id", None)
            _preserve_saved_button_labels(post)
            state["posts"].append(post)
            if not _persist_state(uid, state):
                state["posts"].pop()
                _cleanup_prompt(tg, uid, state)
                _send_prompt(tg, uid, state, "Database save failed, so the original post was kept. Check MongoDB and send it again.")
                return True
            _delete(tg, uid, mid)
            count = len(state["posts"])
            label = "post" if count == 1 else "posts"
            action = "Save Process" if state.get("queue_mode") else "Done"
            next_action = f"Send another post or tap {action}." if count < _MAX_POSTS else f"Tap {action}."
            _send_prompt(tg, uid, state, f"✨ {count} {label} saved. {next_action}", done=True,
                         done_label=action, done_cancel=count < _MAX_POSTS)
            state["step"] = "posts"
            _persist_state(uid, state)
            return True
        if state.get("step") == "auto_source_first":
            linked_chat, linked_mid = _forward_source(msg)
            if not linked_chat or not linked_mid:
                _send_prompt(tg, uid, state, "Forward the FIRST original message from the database channel.")
                _delete(tg, uid, mid)
                return True
            state["auto_source_chat_id"] = int(linked_chat)
            state["auto_source_first_id"] = int(linked_mid)
            state["step"] = "auto_source_last"
            _persist_state(uid, state)
            _cleanup_prompt(tg, uid, state, mid)
            _anime_auto_prompt_range(tg, uid, state, "FIRST message saved. Now forward the LAST message from the same database channel.")
            state["step"] = "auto_source_last"
            _persist_state(uid, state)
            return True
        if state.get("step") == "auto_source_last":
            linked_chat, linked_mid = _forward_source(msg)
            if not linked_chat or not linked_mid or int(linked_chat) != int(state.get("auto_source_chat_id") or 0):
                _send_prompt(tg, uid, state, "The LAST message must be forwarded from the same source channel as the FIRST message.")
                _delete(tg, uid, mid)
                return True
            first_id = int(state.get("auto_source_first_id") or 0)
            if int(linked_mid) < first_id:
                _send_prompt(tg, uid, state, "LAST message ID must be greater than or equal to the FIRST message ID.")
                _delete(tg, uid, mid)
                return True
            _cleanup_prompt(tg, uid, state, mid)
            state["auto_source_last_id"] = int(linked_mid)
            if state.get("animeT_process") and state.get("queue_mode"):
                state["auto_source_chat_id"] = int(linked_chat)
                state["auto_source_first_id"] = first_id
                state["auto_source_last_id"] = int(linked_mid)
                state["step"] = "animeT_starters"
                _persist_state(uid, state)
                _anime_queue_save_task(tg, uid, state)
                return True
            state["step"] = "auto_generating"
            _persist_state(uid, state)
            tg("sendMessage", {"chat_id": uid, "text": "Automatic generation started. The configured helper bots will be checked and messages distributed. Progress updates will appear here."})
            threading.Thread(
                target=_anime_auto_range_worker,
                args=(tg, int(uid), state, int(linked_chat), first_id, int(linked_mid)),
                daemon=True,
                name=f"anime-auto-links-{int(uid)}",
            ).start()
            return True
        if state.get("step") == "range_ready" and normalized_text == "done":
            _delete(tg, uid, mid)
            return handle_callback({
                "data": "anime:range_done",
                "from": msg.get("from") or {},
                "message": {"chat": {"id": cid, "type": "private"}, "message_id": int(state.get("range_panel_id") or 0)},
            }, tg, is_admin, admin_ids)
        if state.get("step") == "range_incomplete":
            if normalized_text == "done" and state.get("range_manual_mode"):
                _delete(tg, uid, mid)
                return handle_callback({
                    "data": "anime:range_manual_done",
                    "from": msg.get("from") or {},
                    "message": {"chat": {"id": cid, "type": "private"}, "message_id": int(state.get("range_panel_id") or 0)},
                }, tg, is_admin, admin_ids)
            url, metadata = _bulk_extract_link(msg)
            if not url:
                _anime_range_panel(tg, uid, state, "No supported URL was found. Send a File Bot URL, or forward a message containing one.")
                return True
            episode, quality, mapping_error = _manual_range_link_target(state, metadata)
            if mapping_error:
                _anime_range_panel(tg, uid, state, mapping_error)
                return True
            links = state.setdefault("range_episode_links", {})
            episode_key = int(episode)
            previous = copy.deepcopy(links.get(episode_key, {}))
            previous_manual_mode = bool(state.get("range_manual_mode"))
            replacement_count = len(state.get("range_manual_replacements") or [])
            existing_url = str((previous or {}).get(quality) or "")
            if existing_url and existing_url != url:
                state.setdefault("range_manual_replacements", []).append({
                    "episode": episode_key,
                    "quality": quality,
                    "replaced_url": existing_url,
                })
            links.setdefault(episode_key, {})[quality] = url
            state["range_manual_mode"] = True
            if not _persist_state(uid, state):
                if previous:
                    links[episode_key] = previous
                else:
                    links.pop(episode_key, None)
                state["range_manual_mode"] = previous_manual_mode
                if state.get("range_manual_replacements"):
                    del state["range_manual_replacements"][replacement_count:]
                _anime_range_panel(tg, uid, state, "MongoDB could not save this link. The message was kept; resend it after checking the database.")
                return True
            _delete(tg, uid, mid)
            _anime_range_panel(
                tg,
                uid,
                state,
                "Manual link saved for Episode {} {}. Send the next URL or use Finish Manual Links when ready.".format(episode, quality),
            )
            return True
        if state.get("step") == "links_range_last":
            linked_chat, linked_mid = _forward_source(msg)
            if not linked_chat or not linked_mid:
                linked_chat, linked_mid = _bulk_parse_message_link(msg, tg)
            if not linked_chat or not linked_mid or int(linked_chat) != int(state.get("bulk_source_chat_id") or 0):
                _send_prompt(tg, uid, state, "The last message must be from the same source chat. Forward the correct last message.")
                _delete(tg, uid, mid)
                return True
            _delete(tg, uid, mid)
            _anime_start_links_range(tg, uid, state, linked_chat, state.get("bulk_range_first_id"), linked_mid)
            return True
        if state.get("step") == "links":
            linked_chat, linked_mid = _forward_source(msg)
            if linked_chat and linked_mid:
                state["step"] = "links_range_last"
                state["bulk_source_chat_id"] = int(linked_chat)
                state["bulk_range_first_id"] = int(linked_mid)
                _persist_state(uid, state)
                _cleanup_prompt(tg, uid, state, mid)
                _send_prompt(tg, uid, state, "The first source message is saved. Forward the last message from the same source chat.")
                return True
            refs = state.get("button_refs") or []
            received = set(int(value) for value in (state.get("link_received_indices") or []))
            available = [i for i in range(len(refs)) if i not in received]
            if not available:
                _send_round(tg, uid, state)
                return True
            url, metadata = _bulk_extract_link(msg)
            if not url:
                _send_prompt(tg, uid, state, "No valid link was detected. Forward the original file-bot link message.")
                return True
            quality = _bulk_detect_quality(metadata)
            if quality:
                matches = [i for i in available if _bulk_detect_quality(refs[i].get("text") or "") == quality]
                if len(matches) != 1:
                    reason = "no matching button was found" if not matches else "multiple pending buttons have the same quality"
                    _send_prompt(tg, uid, state, f"{quality} quality mapping is ambiguous ({reason}). No link was assigned to an incorrect button.")
                    return True
                target_index = matches[0]
            else:
                prompted_index = int(state.get("link_index") or 0)
                if prompted_index not in available:
                    _send_prompt(tg, uid, state, "Quality was not detected. Use the current prompt's exact button order and resend the URL.")
                    return True
                target_index = prompted_index
            ref = refs[target_index]
            post_index = int(ref["post_index"])
            detected_episode = _bulk_detect_episode(metadata)
            expected_episode = _bulk_expected_episode(
                state["posts"][post_index],
                _current_post_count_ordinal(state, post_index),
            )
            if detected_episode is not None and expected_episode is not None and detected_episode != expected_episode:
                _send_prompt(tg, uid, state, f"Episode mismatch: current round Post {post_index + 1} expects Episode {expected_episode}, but this link caption says Episode {detected_episode}. The link was not mapped.")
                return True
            post = state["posts"][post_index]
            if not _set_button_url(post, ref, url):
                _send_prompt(tg, uid, state, "Button mapping could not be updated. Cancel and start the process again.")
                return True
            received.add(target_index)
            state["link_received_indices"] = sorted(received)
            state["link_index"] = len(received)
            if not _persist_state(uid, state):
                received.remove(target_index)
                state["link_received_indices"] = sorted(received)
                _send_prompt(tg, uid, state, "MongoDB save failed. The link mapping was not saved. Send the same link again.")
                return True
            _cleanup_prompt(tg, uid, state, mid)
            if len(received) >= len(refs):
                _animeT_setup_complete(tg, uid, state)
            else:
                _ask_link(tg, uid, state)
            return True
        return False
