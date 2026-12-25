"""Combined caption + cover workflow started with /change."""
from core import delivery_pin
import html
from features import destination_picker as _destination_picker
import os
import json
import re
import secrets
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
import requests
from core import telegram_limits
from contextvars import copy_context
from urllib.parse import urlparse
from PIL import Image

_LOCK = threading.RLock()
_STATES = {}
_TASK_QUEUE_RUNNING = set()
_QUEUE_CLIENT = None
_QUEUE_COLLECTION = None
_QUEUE_ITEMS_COLLECTION = None
_FILE_FIELDS = ("video", "document", "photo", "audio", "animation", "voice")

def _queue_collection():
    """Return a Mongo collection for durable /change queue snapshots."""
    global _QUEUE_CLIENT, _QUEUE_COLLECTION
    if _QUEUE_COLLECTION is not None:
        return _QUEUE_COLLECTION
    uri = os.environ.get("MONGODB_URI", "").strip()
    database = os.environ.get("MONGODB_DATABASE", "").strip()
    if not uri or not database:
        return None
    try:
        from pymongo import MongoClient
        _QUEUE_CLIENT = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
        _QUEUE_COLLECTION = _QUEUE_CLIENT[database]["change_task_queues"]
        return _QUEUE_COLLECTION
    except Exception as exc:
        print(f"CHANGE QUEUE DB INIT ERROR: {exc}", flush=True)
        return None

def _queue_items_collection():
    global _QUEUE_ITEMS_COLLECTION
    if _QUEUE_ITEMS_COLLECTION is not None:
        return _QUEUE_ITEMS_COLLECTION
    collection = _queue_collection()
    if collection is None:
        return None
    try:
        _QUEUE_ITEMS_COLLECTION = collection.database["change_task_queue_items"]
        _QUEUE_ITEMS_COLLECTION.create_index(
            [("uid", 1), ("sequence", 1)],
            name="change_task_queue_order",
        )
        return _QUEUE_ITEMS_COLLECTION
    except Exception as exc:
        print(f"CHANGE QUEUE ITEMS DB INIT ERROR: {exc}", flush=True)
        return None

def _queue_migrate_legacy(uid):
    collection = _queue_collection()
    items = _queue_items_collection()
    if collection is None or items is None:
        return False
    try:
        uid = int(uid)
        record = collection.find_one({"_id": str(uid)}) or {}
        legacy_tasks = record.get("tasks")
        if not isinstance(legacy_tasks, list):
            return True
        for sequence, original_task in enumerate(legacy_tasks, 1):
            if not isinstance(original_task, dict):
                continue
            task = dict(original_task)
            task_id = str(task.get("change_task_id") or f"legacy-{sequence}")
            task["change_task_id"] = task_id
            items.update_one(
                {"_id": f"{uid}:{task_id}"},
                {"$set": {"uid": uid, "sequence": sequence, "task": task}},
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
        print(f"CHANGE QUEUE LEGACY MIGRATION ERROR uid={uid}: {exc}", flush=True)
        return False

def _queue_count(uid):
    items = _queue_items_collection()
    if items is None or not _queue_migrate_legacy(uid):
        return None
    try:
        return int(items.count_documents({"uid": int(uid)}))
    except Exception as exc:
        print(f"CHANGE QUEUE COUNT ERROR uid={uid}: {exc}", flush=True)
        return None

def _queue_peek(uid):
    items = _queue_items_collection()
    if items is None or not _queue_migrate_legacy(uid):
        return None
    try:
        record = items.find_one({"uid": int(uid)}, sort=[("sequence", 1)])
        task = (record or {}).get("task")
        return dict(task) if isinstance(task, dict) else None
    except Exception as exc:
        print(f"CHANGE QUEUE HEAD LOAD ERROR uid={uid}: {exc}", flush=True)
        return None

def _queue_append(uid, task):
    collection = _queue_collection()
    items = _queue_items_collection()
    if collection is None or items is None or not _queue_migrate_legacy(uid):
        return False
    try:
        uid = int(uid)
        saved = dict(task)
        task_id = str(saved.get("change_task_id") or secrets.token_hex(12))
        saved["change_task_id"] = task_id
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
            {"$set": {"uid": uid, "sequence": sequence, "task": saved}},
            upsert=True,
        )
        collection.update_one(
            {"_id": str(uid)},
            {"$set": {
                "task_count": count + 1,
                "total_count": count + 1,
                "updated_at": time.time(),
            }},
            upsert=True,
        )
        return True
    except Exception as exc:
        print(f"CHANGE QUEUE APPEND ERROR uid={uid}: {exc}", flush=True)
        return False

def _queue_update_task(uid, task):
    items = _queue_items_collection()
    task_id = str((task or {}).get("change_task_id") or "")
    if items is None or not task_id:
        return False
    try:
        result = items.update_one(
            {"_id": f"{int(uid)}:{task_id}", "uid": int(uid)},
            {"$set": {"task": dict(task), "updated_at": time.time()}},
        )
        return getattr(result, "matched_count", 1) > 0
    except Exception as exc:
        print(f"CHANGE QUEUE TASK SAVE ERROR uid={uid} task={task_id}: {exc}", flush=True)
        return False

def _queue_set_status(uid, running=None, active_task_id=None, total_count=None):
    collection = _queue_collection()
    if collection is None:
        return False
    values = {"updated_at": time.time()}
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
        print(f"CHANGE QUEUE STATUS SAVE ERROR uid={uid}: {exc}", flush=True)
        return False

def _queue_pop(uid, task_id):
    items = _queue_items_collection()
    collection = _queue_collection()
    if items is None or collection is None or not _queue_migrate_legacy(uid):
        return False
    try:
        result = items.delete_one({"_id": f"{int(uid)}:{str(task_id)}", "uid": int(uid)})
        if not getattr(result, "deleted_count", 1):
            return False
        count = int(items.count_documents({"uid": int(uid)}))
        collection.update_one(
            {"_id": str(int(uid))},
            {"$set": {"task_count": count, "active_task_id": "", "updated_at": time.time()}},
        )
        return True
    except Exception as exc:
        print(f"CHANGE QUEUE ADVANCE ERROR uid={uid}: {exc}", flush=True)
        return False

def _queue_progress_persist(uid, task, destination=None):
    items = _queue_items_collection()
    task_id = str((task or {}).get("change_task_id") or "")
    if items is None or not task_id:
        return False
    try:
        cursors = task.get("change_delivery_cursors") or {}
        pins = task.get("first_delivery_ids") or {}
        # Concurrent destinations must never overwrite each other's newer receipts.
        if destination is None:
            fields = {"task.change_delivery_cursors": dict(cursors), "task.first_delivery_ids": dict(pins)}
        else:
            key = str(int(destination))
            fields = {"task.change_delivery_cursors." + key: dict(cursors[key])}
            if key in pins:
                fields["task.first_delivery_ids." + key] = pins[key]
        result = items.update_one(
            {"_id": f"{int(uid)}:{task_id}", "uid": int(uid)},
            {"$set": dict(fields, updated_at=time.time())},
        )
        return getattr(result, "matched_count", 1) > 0
    except Exception as exc:
        print(f"CHANGE QUEUE CHECKPOINT ERROR uid={uid} task={task_id}: {exc}", flush=True)
        return False

def _queue_clear(uid):
    collection = _queue_collection()
    items = _queue_items_collection()
    if collection is None or items is None:
        print(f"CHANGE QUEUE DB UNAVAILABLE uid={uid}; queue clear skipped", flush=True)
        return False
    try:
        items.delete_many({"uid": int(uid)})
        collection.delete_one({"_id": str(int(uid))})
        return True
    except Exception as exc:
        print(f"CHANGE QUEUE CLEAR ERROR uid={uid}: {exc}", flush=True)
        return False
_FIXED_DESTINATIONS = tuple(int(x) for x in os.getenv("CHANGE_DESTINATION_IDS", "").split(",") if x.strip())
API = "https://api.telegram.org/bot{}"
_HTTP = requests.Session()
_CHAT_ACTION_SETTER = None
_PROCESS_CANCEL_CHECKER = None

class _ChangeProcessCancelled(BaseException):
    """Stop a superseded /change task without entering its normal error path."""


class _ChangeQueueCheckpointFailed(Exception):
    """Stop a durable queue task when its delivery cursor cannot be saved."""

def set_process_cancel_checker(callback):
    global _PROCESS_CANCEL_CHECKER
    _PROCESS_CANCEL_CHECKER = callback if callable(callback) else None

def _check_process_cancelled():
    checker = _PROCESS_CANCEL_CHECKER
    if callable(checker) and not checker():
        raise _ChangeProcessCancelled()


def set_chat_action_setter(callback):
    """Attach the owner chat-action setter used during direct media uploads."""
    global _CHAT_ACTION_SETTER
    _CHAT_ACTION_SETTER = callback


def _delete(tg, uid, mid):
    if uid and mid:
        result = tg("deleteMessage", {"chat_id": int(uid), "message_id": int(mid)})
        if not result.get("ok"):
            description = str(result.get("description") or "").lower()
            # The core dispatcher may already have deleted an admin's private
            # input immediately on receipt. Treat that idempotent cleanup case
            # as success rather than logging a false feature failure.
            if "message to delete not found" not in description and "message_id_invalid" not in description:
                print(f"CHANGE DELETE FAILED chat={uid} message={mid}: {result}", flush=True)
        return result
    return {"ok": False}


def _quality_keyboard(labels, include_default=False, callback_prefix="quality"):
    choices = list(labels)
    rows = []
    if include_default:
        rows.append([{"text": "Dᴇғᴀᴜʟᴛ", "callback_data": "change:quality-default"}])
    rows.extend([
        [{"text": label, "callback_data": "change:{}:{}".format(callback_prefix, label.lower())}
         for label in choices[index:index + 2]]
        for index in range(0, len(choices), 2)
    ])
    return {"inline_keyboard": rows}


def _quality_mode_prompt(tg, uid, state):
    return _prompt(
        tg, uid, state,
        "Quality variable detected. Choose processing mode:",
        {"inline_keyboard": [[
            {"text": "Batch", "callback_data": "change:quality-mode:batch"},
            {"text": "Multiple", "callback_data": "change:quality-mode:multiple"},
        ]]},
    )


def _batch_start_prompt(tg, uid, state):
    return _prompt(
        tg, uid, state,
        "Batch mode selected. Select Starting Quality (480p, 720p, 1080p, or 4K):",
        _quality_keyboard(("480p", "720p", "1080p", "4K"), include_default=True, callback_prefix="batch-start"),
    )


def _batch_final_prompt(tg, uid, state):
    labels = ("480p", "720p", "1080p", "4K")
    start = max(0, min(3, int(state.get("quality_start") or 0)))
    return _prompt(
        tg, uid, state,
        "Select Final Quality for Batch mode (same as or higher than Starting Quality):",
        _quality_keyboard(labels[start:], callback_prefix="batch-final"),
    )


def _quality_start_prompt(tg, uid, state):
    return _prompt(tg, uid, state, "Multiple mode selected. Select Starting Quality (480p, 720p, 1080p, or 4K):", _quality_keyboard(("480p", "720p", "1080p", "4K"), include_default=True, callback_prefix="quality-start"))

def _quality_final_prompt(tg, uid, state):
    labels = ("480p", "720p", "1080p", "4K")
    start = max(0, min(3, int(state.get("quality_start") or 0)))
    return _prompt(tg, uid, state, "Select Final Quality (same as or higher than Starting Quality):", _quality_keyboard(labels[start:], callback_prefix="quality-final"))


def _quality_sequence_label(start, final):
    labels = ("480p", "720p", "1080p", "4K")
    first = max(0, min(3, int(start or 0)))
    last = max(first, min(3, int(final if final is not None else 3)))
    return " → ".join(labels[first:last + 1])


def _quality_progress(state):
    labels = ("480p", "720p", "1080p", "4K")
    total = int(state.get("count") or 0)
    shift = int(state.get("quality_shift") or 0)
    if not shift:
        return "Total processed: {}".format(total)
    start = max(0, min(3, int(state.get("quality_start") or 0)))
    final = max(start, min(3, int(state.get("quality_final", 3))))
    done = max(0, int(state.get("quality_count") or 0))
    stage = min(final, start + done // shift)
    current = done - max(0, final - start) * shift if stage == final else done % shift
    current_label = "{} (final quality)".format(current) if stage == final else "{}/{}".format(current, shift)
    return (
        "Total processed: {}\nQuality Shift: {}\nCurrent Quality: {}\n"
        "Current Quality Count: {}\nOverall Quality Progress: {}"
    ).format(total, _quality_sequence_label(start, final), labels[stage], current_label, done)


def _progress_prompt(tg, uid, state, text, reply_markup=None):
    progress_mid = int(state.get("progress_message_id") or 0)
    if progress_mid:
        payload = {"chat_id": int(uid), "message_id": progress_mid, "text": str(text or ""), "parse_mode": "HTML", "_bypass_active_panel_router": True}
        if reply_markup == {"remove_keyboard": True}:
            payload["reply_markup"] = {"inline_keyboard": []}
        elif reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = tg("editMessageText", payload)
        if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
            return result if result.get("ok") else {"ok": True, "result": {"message_id": progress_mid}}
        return result
    return _prompt(tg, uid, state, text, reply_markup)


def _complete_change_task_report(tg, uid, state, text):
    task_id = str(state.get("change_task_id") or "")
    if not task_id:
        return _progress_prompt(tg, uid, state, text)
    state["change_report_text"] = str(text or "")
    state["change_report_pending"] = True
    if not _queue_update_task(uid, state):
        raise _ChangeQueueCheckpointFailed("MongoDB could not save the final /change report before publishing it.")
    result = _progress_prompt(tg, uid, state, text)
    if not result.get("ok"):
        raise _ChangeQueueCheckpointFailed("Telegram could not update the /change final report panel.")
    state["change_report_pending"] = False
    state["change_report_completed"] = True
    if not _queue_update_task(uid, state):
        raise _ChangeQueueCheckpointFailed("MongoDB could not confirm the completed /change report.")
    return result


def _prompt(tg, uid, state, text, reply_markup=None):
    raw = str(text or "")
    if state.get("task_number") and state.get("step") == "cover":
        raw = f"Task {state['task_number']} of 100\n" + raw
    if "<b>" not in raw and "<i>" not in raw:
        raw = "<i>" + html.escape(raw) + "</i>"
    progress_mid = int(state.get("progress_message_id") or 0)
    if progress_mid:
        payload = {"chat_id": int(uid), "message_id": progress_mid, "text": raw, "parse_mode": "HTML", "_bypass_active_panel_router": True}
        if reply_markup == {"remove_keyboard": True} or reply_markup is None:
            payload["reply_markup"] = {"inline_keyboard": []}
        else:
            payload["reply_markup"] = reply_markup
        result = tg("editMessageText", payload)
        if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
            return result if result.get("ok") else {"ok": True, "result": {"message_id": progress_mid}}
        return result
    payload = {"chat_id": int(uid), "text": raw, "parse_mode": "HTML", "_bypass_active_panel_router": True}
    if reply_markup and not reply_markup.get("remove_keyboard"):
        payload["reply_markup"] = reply_markup
    result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state["progress_message_id"] = mid
            if mid not in state.setdefault("bot_messages", []):
                state["bot_messages"].append(mid)
    else:
        print(f"CHANGE PROMPT FAILED admin={uid}: {result}", flush=True)
    return result


def _cleanup(tg, uid, state, incoming_mid=None, keep_progress=True):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    progress_mid = int(state.get("progress_message_id") or 0) if keep_progress else 0
    for mid in list(state.get("bot_messages") or []):
        if progress_mid and int(mid or 0) == progress_mid:
            continue
        _delete(tg, uid, mid)
    state["bot_messages"] = [progress_mid] if progress_mid else []
    if not keep_progress:
        state.pop("progress_message_id", None)
    state.pop("destination_prompt_message_id", None)

def _count_pattern():
    # "full" adds the complete Episode label without changing existing output.
    return re.compile(
        r"\{\s*(?P<full>full\s*)?(?P<start>\d+)?\s*count"
        r"(?:\s*[xX]\s*(?P<multiplier>\d+))?\s*\}", re.I
    )


def _count_start(text):
    """Validate count-token syntax; each token has its own start, padding and step."""
    # Keep validation aligned with the replacement regex so valid numbers never
    # remain silently unreplaced in the caption.
    return 1, ""


def _replace_count(text, entities, count):
    """Replace count variables with per-token starts, multipliers and padding."""
    text = str(text or "")
    matches = list(_count_pattern().finditer(text))
    if not matches:
        return text, [dict(e) for e in (entities or [])]

    def replacement(match):
        token = match.group("start")
        multiplier = int(match.group("multiplier") or 1)
        ordinal = max(1, int(count))
        # No explicit start: preserve {countX2} => 2, 4, 6...
        if token is None:
            rendered = str(ordinal * multiplier)
            return "𝐄ᴘɪsᴏᴅᴇ: " + rendered if match.group("full") else rendered
        # A single zero means "start at 1, zero-pad to 2 digits":
        # {0countX2} => 01, 03, 05...; {02countX2} => 02, 04, 06...
        if token == "0":
            start, width = 1, 2
        else:
            start = max(1, int(token))
            width = len(token) if token.startswith("0") else 0
        value = start + (ordinal - 1) * multiplier
        rendered = f"{value:0{width}d}" if width else str(value)
        return "𝐄ᴘɪsᴏᴅᴇ: " + rendered if match.group("full") else rendered

    out, cursor, changes = [], 0, []
    for match in matches:
        value = replacement(match)
        out.extend((text[cursor:match.start()], value))
        changes.append((match, value))
        cursor = match.end()
    out.append(text[cursor:])

    def u16(index):
        return len(text[:index].encode("utf-16-le")) // 2

    def map_offset(offset, end=False):
        delta = 0
        for match, value in changes:
            start, stop = u16(match.start()), u16(match.end())
            new_len = len(value.encode("utf-16-le")) // 2
            if offset <= start:
                break
            if offset < stop:
                return start + delta + (new_len if end else 0)
            delta += new_len - (stop - start)
        return offset + delta

    adjusted = []
    for item in entities or []:
        entity = dict(item)
        try:
            start = int(entity.get("offset") or 0)
            stop = start + int(entity.get("length") or 0)
        except (TypeError, ValueError):
            continue
        new_start, new_stop = map_offset(start), map_offset(stop, True)
        entity["offset"] = max(0, new_start)
        entity["length"] = max(0, new_stop - new_start)
        adjusted.append(entity)
    return "".join(out), adjusted

def _quality_pattern():
    # "fullquality" and "fullqualityd" return the complete styled field.
    return re.compile(r"\{\s*(full\s*)?quality(d)?\s*\}", re.I)


def _replace_quality(text, entities, quality):
    text = str(text or "")
    matches = list(_quality_pattern().finditer(text))
    if not matches:
        return text, [dict(e) for e in (entities or [])]
    out, changes, cursor = [], [], 0
    for match in matches:
        stage = min(3, max(0, int(quality)))
        quality_value = ("480p [SD]", "720p [HD]", "1080p [FHD]", "4K [UHD]")[stage] if match.group(2) else ("480p", "720p", "1080p", "4K")[stage]
        value = "𝐐ᴜᴀʟɪᴛʏ: " + quality_value if match.group(1) else quality_value
        out.extend((text[cursor:match.start()], value))
        changes.append((match, value))
        cursor = match.end()
    out.append(text[cursor:])
    def u16(index):
        return len(text[:index].encode("utf-16-le")) // 2
    def mapped(offset, is_end=False):
        delta = 0
        for match, value in changes:
            start, stop = u16(match.start()), u16(match.end())
            new_len = len(value.encode("utf-16-le")) // 2
            if offset <= start:
                break
            if offset < stop:
                return start + delta + (new_len if is_end else 0)
            delta += new_len - (stop-start)
        return offset + delta
    result = []
    for item in entities or []:
        entity = dict(item)
        try:
            start = int(entity.get("offset") or 0)
            end = start + int(entity.get("length") or 0)
            ns, ne = mapped(start), mapped(end, True)
            entity["offset"], entity["length"] = max(0, ns), max(0, ne-ns)
        except (TypeError, ValueError):
            continue
        result.append(entity)
    return "".join(out), result


def _media(msg):
    photo = msg.get("photo") or []
    if photo:
        best = max(
            (item for item in photo if isinstance(item, dict) and item.get("file_id")),
            key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0),
            default=None,
        )
        if best:
            return best["file_id"], "photo", "photo.jpg", "image/jpeg"
    for field in _FILE_FIELDS:
        obj = msg.get(field) or {}
        if obj.get("file_id"):
            default_name = "video.mp4" if field == "video" else ("audio.mp3" if field == "audio" else "file.bin")
            return obj["file_id"], field, obj.get("file_name") or default_name, obj.get("mime_type", "")
    return None, None, None, ""


def _cover_id(msg):
    photos = msg.get("photo") or []
    if photos:
        best = max(
            (item for item in photos if isinstance(item, dict) and item.get("file_id")),
            key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0),
            default=None,
        )
        if best:
            return best.get("file_id")
    doc = msg.get("document") or {}
    mime = str(doc.get("mime_type") or "").lower()
    filename = str(doc.get("file_name") or "").lower()
    image_extension = filename.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"))
    if doc.get("file_id") and (mime.startswith("image/") or image_extension):
        return doc.get("file_id")
    return None


def _download_cover(token, file_id, path):
    info = _telegram_http_post(API.format(token) + "/getFile", json={"file_id": file_id}, timeout=(5, 20)).json()
    if not info.get("ok"):
        raise RuntimeError(info.get("description", "Telegram cover lookup failed"))
    url = "https://api.telegram.org/file/bot{}/{}".format(token, info["result"]["file_path"])
    with telegram_limits.get(_HTTP, url, stream=True, timeout=(5, 45)) as response, open(path, "wb") as out:
        response.raise_for_status()
        for chunk in response.iter_content(262144):
            if chunk:
                out.write(chunk)


def _bot_admin_check(tg, chat_id, require_post=False):
    """Require the bot to be an administrator before reading/copying chat posts."""
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not me.get("ok") or not bot_id:
        return False, "Could not verify the bot account with Telegram."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this chat.")
    status = str((member.get("result") or {}).get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in both source and destination chats."
    if require_post and status != "creator" and (member.get("result") or {}).get("can_post_messages") is False:
        return False, "Bot needs the Post Messages permission in the destination channel."
    return True, ""



def _destination_prompt(tg, uid, state, message):
    return _destination_picker.show(
        tg, uid, state, message,
        destinations=state.get("destination_names") or [],
        prompt_id_key="destination_prompt_message_id",
        tracked_ids_key="bot_messages",
    )


def _destination_keyboard(state):
    return _destination_picker.keyboard(state)


def _forwarded_source_message(msg, tg=None):
    """Resolve a forwarded source post or a public/private t.me message link."""
    origin = msg.get("forward_origin") or {}
    source = {}
    source_mid = 0
    if origin.get("type") == "channel":
        source = origin.get("chat") or {}
        source_mid = origin.get("message_id") or 0
    elif origin.get("type") == "chat":
        source = origin.get("sender_chat") or {}
        source_mid = origin.get("message_id") or 0
    if not source:
        source = msg.get("forward_from_chat") or {}
        source_mid = msg.get("forward_from_message_id") or source_mid
    try:
        chat_id, message_id = int(source.get("id") or 0), int(source_mid or 0)
    except (TypeError, ValueError):
        chat_id, message_id = 0, 0
    if chat_id and message_id:
        return chat_id, message_id

    raw_text = str(msg.get("text") or msg.get("caption") or "")
    links = [
        str(entity.get("url") or "")
        for entity in (msg.get("entities") or msg.get("caption_entities") or [])
        if isinstance(entity, dict) and entity.get("type") == "text_link" and entity.get("url")
    ]
    links.extend(re.findall(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>]+", raw_text, re.I))
    for candidate in links:
        try:
            candidate = str(candidate or "").strip().rstrip(".,);]}>")
            parsed = urlparse(candidate if "://" in candidate else "https://" + candidate)
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 3 and parts[0].lower() == "c" and parts[1].isdigit() and parts[2].isdigit():
                return int("-100" + parts[1]), int(parts[2])
            if len(parts) >= 3 and parts[0].lower() == "s":
                username, raw_mid = parts[1], parts[2]
            elif len(parts) >= 2:
                username, raw_mid = parts[0], parts[1]
            else:
                continue
            if not raw_mid.isdigit() or username.startswith("+") or username.lower() in {"joinchat", "c"} or tg is None:
                continue
            info = tg("getChat", {"chat_id": "@" + username})
            chat = (info.get("result") or {}) if info.get("ok") else {}
            if str(chat.get("type") or "") in {"channel", "supergroup", "group"}:
                return int(chat.get("id") or 0), int(raw_mid)
        except (TypeError, ValueError, IndexError):
            continue
    return 0, 0


def _telegram_retryable(payload, status_code=None):
    payload = payload if isinstance(payload, dict) else {}
    try:
        code = int(payload.get("error_code") or status_code or 0)
    except (TypeError, ValueError):
        code = 0
    if code == 429 or code >= 500 or (payload.get("parameters") or {}).get("retry_after") is not None:
        return True
    description = str(payload.get("description") or "").lower()
    return any(term in description for term in (
        "too many requests", "internal server error", "bad gateway",
        "service unavailable", "gateway timeout", "timed out",
        "timeout", "temporarily unavailable", "temporary network",
    ))


def _telegram_source_message_missing(payload):
    """Return True only for Telegram's explicit missing/deleted source-message errors."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        code = int(payload.get("error_code") or 0)
    except (TypeError, ValueError):
        code = 0
    if code and code != 400:
        return False
    description = str(payload.get("description") or "").strip().lower()
    return any(phrase in description for phrase in (
        "message to copy not found",
        "message to forward not found",
        "message_id_invalid",
        "message identifier is not specified",
    ))

def _change_message_is_video(message):
    """Return True for Telegram video messages, including video documents."""
    message = message if isinstance(message, dict) else {}
    video = message.get("video") or {}
    document = message.get("document") or {}
    document_is_video = (
        str(document.get("mime_type") or "").lower().startswith("video/")
        or str(document.get("file_name") or "").lower().endswith(
            (".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg", ".3gp")
        )
    )
    return bool(video.get("file_id") or (document.get("file_id") and document_is_video))


def _change_message_eligible(message, cover_required=False):
    """Only posts whose text/caption can be changed; never stickers or service events."""
    message = message if isinstance(message, dict) else {}
    if cover_required:
        return _change_message_is_video(message)
    if message.get("text") is not None:
        return True
    if message.get("caption") is not None:
        return True
    return any(
        bool(message.get(field))
        for field in ("video", "document", "photo", "audio", "animation", "voice")
    )


def _inspect_change_source_message(tg, source_chat, source_mid, metadata_chat_id):
    """Fetch full source metadata via a temporary forward, then remove that probe."""
    probe = _telegram_with_retry(tg, "forwardMessage", {
        "chat_id": int(metadata_chat_id),
        "from_chat_id": int(source_chat),
        "message_id": int(source_mid),
    })
    if not probe.get("ok"):
        return None, probe
    message = probe.get("result") or {}
    probe_mid = int(message.get("message_id") or 0)
    if probe_mid:
        _telegram_with_retry(tg, "deleteMessage", {
            "chat_id": int(metadata_chat_id),
            "message_id": probe_mid,
        })
    return message, None


def _collect_change_range_sources(tg, source_chat, first_id, last_id, metadata_chat_id, cover_required=False):
    """Pre-scan a quality range so only editable source posts form count rounds."""
    messages = []
    missing = ignored = 0
    errors = []
    for source_mid in range(int(first_id), int(last_id) + 1):
        _check_process_cancelled()
        message, error = _inspect_change_source_message(
            tg, source_chat, source_mid, metadata_chat_id
        )
        if error is not None:
            description = str(error.get("description") or "Could not inspect source message")
            if _telegram_source_message_missing(error):
                missing += 1
                continue
            if _telegram_source_message_unforwardable(error):
                ignored += 1
                continue
            errors.append("Source message {} metadata: {}".format(source_mid, description[:120]))
            break
        if not _change_message_eligible(message, cover_required=cover_required):
            ignored += 1
            continue
        message = dict(message)
        message["_change_source_message_id"] = int(source_mid)
        messages.append(message)
    return messages, missing, ignored, errors


def _telegram_source_message_unforwardable(payload):
    """Return True for permanent Telegram restrictions that affect forwarding only."""
    payload = payload if isinstance(payload, dict) else {}
    try:
        code = int(payload.get("error_code") or 0)
    except (TypeError, ValueError):
        code = 0
    if code and code != 400:
        return False
    description = str(payload.get("description") or "").strip().lower()
    return any(phrase in description for phrase in (
        "message can't be forwarded",
        "message cannot be forwarded",
        "message is not available for forwarding",
    ))


def _telegram_retry_delay(payload, attempt):
    retry_after = (payload or {}).get("parameters", {}).get("retry_after")
    if retry_after is not None:
        try:
            # Telegram's retry_after is authoritative: never cap or shorten it.
            return max(1, int(retry_after))
        except (TypeError, ValueError):
            return 1
    return min(8, 2 ** max(0, int(attempt)))


def _telegram_http_post_with_retry(url, *args, **kwargs):
    """Retry only transient Telegram/network failures; rewind upload streams each time."""
    sending = str(url).rsplit("/", 1)[-1].startswith(("send", "copy", "forward"))
    files = kwargs.get("files") or {}
    last_error = None
    attempt = 0
    while True:
        _check_process_cancelled()
        for item in files.values():
            stream = item[1] if isinstance(item, (tuple, list)) and len(item) > 1 else item
            try:
                stream.seek(0)
            except (AttributeError, OSError):
                pass
        try:
            response = telegram_limits.post(_HTTP, url, *args, check=_check_process_cancelled, **kwargs)
            _check_process_cancelled()
            try:
                payload = response.json()
            except Exception:
                payload = {}
            if payload.get("ok") or not _telegram_retryable(payload, getattr(response, "status_code", None)):
                return response
            parameters = payload.get("parameters") or {}
            is_flood_wait = int(payload.get("error_code") or getattr(response, "status_code", 0) or 0) == 429 or parameters.get("retry_after") is not None
            if (sending or attempt >= 3) and not is_flood_wait:
                return response
            last_error = payload.get("description") or "Telegram upload failed"
            time.sleep(_telegram_retry_delay(payload, attempt))
            attempt += int(not is_flood_wait)
            continue
        except Exception as exc:
            last_error = str(exc)
            if sending or attempt >= 3:
                raise
            time.sleep(min(8, 2 ** attempt))
            attempt += 1


def _telegram_http_post(url, *args, **kwargs):
    """Show the matching native upload action while change.py sends media."""
    method = str(url or "").rsplit("/", 1)[-1].split("?", 1)[0]
    action = {
        "sendVideo": "upload_video",
        "sendPhoto": "upload_photo",
        "sendAnimation": "upload_video",
        "sendVoice": "upload_voice",
        "sendDocument": "upload_document",
    }.get(method)
    if action and _CHAT_ACTION_SETTER:
        _CHAT_ACTION_SETTER(action)
    try:
        return _telegram_http_post_with_retry(url, *args, **kwargs)
    finally:
        if action and _CHAT_ACTION_SETTER:
            _CHAT_ACTION_SETTER("typing")


def _telegram_with_retry(call, *args, **kwargs):
    """Honor Telegram flood waits exactly; keep other transient retries bounded."""
    attempt = 0
    while True:
        result = call(*args, **kwargs)
        if result.get("ok") or not _telegram_retryable(result):
            return result
        parameters = result.get("parameters") or {}
        is_flood_wait = int(result.get("error_code") or 0) == 429 or parameters.get("retry_after") is not None
        if not is_flood_wait and (attempt >= 3 or (args and str(args[0]).startswith(("send", "forward", "copy")))):
            return result
        time.sleep(_telegram_retry_delay(result, attempt))
        attempt += int(not is_flood_wait)

class _ChangeReceipt:
    """Checkpoint non-idempotent sends separately from subsequent caption edits."""
    def __init__(self, uid, task, destination):
        self.uid, self.task, self.destination = uid, task, destination
        self.enabled = bool(task and task.get("change_task_id"))
        self.cursor = (task.setdefault("change_delivery_cursors", {}).setdefault(str(destination), {})
                       if self.enabled else {})

    def save(self, **values):
        if self.enabled:
            self.cursor.update(values)
            if not _queue_progress_persist(self.uid, self.task, self.destination):
                raise _ChangeQueueCheckpointFailed("Could not save the delivery position. Check the destination.")

    def send(self, source_mid, action):
        if not self.enabled:
            return action()
        telegram_limits.check_pending()
        if self.cursor.get("phase") == "sending":
            raise _ChangeQueueCheckpointFailed("Unconfirmed delivery. Check the destination before continuing.")
        if self.cursor.get("phase") in {"editing", "waiting"} and self.cursor["pending_id"] != source_mid:
            raise _ChangeQueueCheckpointFailed("The source changed. Check the saved copy before continuing.")
        if self.cursor.get("phase") == "editing":
            return {"ok": True, "result": {"message_id": self.cursor["copy_id"]}}
        if self.cursor.get("phase") == "waiting":
            telegram_limits.gate.wait("bot", until=self.cursor["retry_at"])
        def transition(deadline):
            self.save(phase="waiting" if deadline is not None else "sending",
                      pending_id=source_mid, retry_at=deadline)
        transition(None)
        with telegram_limits.operation(checkpoint=transition):
            result = action()
        if not result.get("ok") and _telegram_source_message_missing(result):
            self.save(phase="ready")
        return result


def _copy_change_range(tg, source_chat, first_id, last_id, destination, caption, entities, count_start, token="", cover_id=None, metadata_chat_id=None, start_ordinal=1, source_message_override=None, quality_shift=0, quality_start=0, quality_final=3, progress_callback=None, quality_stage_override=None, round_count=False, resume_after_id=0, completed_before=0, pin_state=None):
    """Copy in ascending message-ID order; stop at the first unavailable or failed item."""
    copied = max(0, int(completed_before or 0))
    skipped = missing = ignored = 0
    errors = []
    delivered_message_ids = []
    quality_final_stage = max(0, min(3, int(quality_final if quality_final is not None else 3)))
    quality_start_stage = min(quality_final_stage, max(0, int(quality_start or 0)))
    metadata_chat_id = int(metadata_chat_id or destination)

    receipt = _ChangeReceipt(metadata_chat_id, pin_state, destination)
    resume_after_id = max(int(first_id) - 1, int(resume_after_id or 0))
    for source_mid in range(resume_after_id + 1, last_id + 1):
        _check_process_cancelled()
        source_message = dict(source_message_override or {}) if source_message_override is not None else {}
        if source_message_override is None:
            source_message, probe_error = _inspect_change_source_message(
                tg, source_chat, source_mid, metadata_chat_id
            )
            if probe_error is not None:
                description = str(probe_error.get("description") or "Could not inspect source message")
                if _telegram_source_message_missing(probe_error):
                    missing += 1
                    continue
                if _telegram_source_message_unforwardable(probe_error):
                    # Service notifications and protected/non-forwardable posts
                    # are outside the editable-post range; ignore and continue.
                    ignored += 1
                    continue
                skipped += 1
                errors.append("Source message {} metadata: {} (stopped here to preserve sequence)".format(
                    source_mid, description[:120]
                ))
                break

        # Telegram message IDs also include stickers and service notifications.
        # Neither can receive a replacement caption/cover, so they must not
        # consume count/quality variables or enter the destination.
        if not _change_message_eligible(source_message, cover_required=bool(cover_id)):
            ignored += 1
            continue

        # For video+poster replacement, do not publish a normal copy first.
        # Send the final video with its cover directly, avoiding a visible duplicate
        # and an unnecessary delete request in the destination.
        video = source_message.get("video") or {}
        document = source_message.get("document") or {}
        document_is_video = bool(document.get("file_id")) and _change_message_is_video(source_message)
        video_file = video.get("file_id") or (document.get("file_id") if document_is_video else None)
        if cover_id and not video_file:
            skipped += 1
            errors.append("Source message {}: custom covers are supported for video messages only (stopped here to preserve sequence)".format(source_mid))
            break

        result = None
        dest_mid = 0
        delivered_mid = 0
        if not (cover_id and video_file and token):
            payload = {"chat_id": int(destination), "from_chat_id": int(source_chat), "message_id": source_mid}
            markup = source_message.get("reply_markup")
            if markup and markup.get("inline_keyboard"):
                payload["reply_markup"] = markup
            result = receipt.send(source_mid, lambda: telegram_limits.call(tg, "copyMessage", payload))
            if not result.get("ok"):
                description = str(result.get("description") or "Copy failed")
                if _telegram_source_message_missing(result):
                    missing += 1
                    continue
                skipped += 1
                errors.append("Source message {}: {} (stopped here to preserve sequence)".format(source_mid, description[:160]))
                break

            dest_mid = int((result.get("result") or {}).get("message_id") or 0)
            delivered_mid = dest_mid
            if not dest_mid:
                skipped += 1
                errors.append("Source message {}: Telegram returned no destination message ID (stopped here to preserve sequence)".format(source_mid))
                break

        # Count values advance for each successfully copied source message.
        # In quality mode they restart at the beginning of each quality batch.
        ordinal_offset = (copied % int(quality_shift)) if quality_shift else copied
        ordinal = max(1, int(start_ordinal)) if round_count else max(1, int(start_ordinal) + ordinal_offset)
        new_value = None
        new_entities = []
        if caption is not None:
            new_value, new_entities = _replace_count(caption, entities, ordinal)
            if quality_stage_override is not None:
                new_value, new_entities = _replace_quality(new_value, new_entities, quality_stage_override)
            elif quality_shift:
                stage = min(quality_final_stage, int(quality_start_stage) + copied // int(quality_shift))
                new_value, new_entities = _replace_quality(new_value, new_entities, stage)

        stop_after_current = False
        if cover_id and video_file and token:
            original_caption = str(source_message.get("caption") or "")
            poster_caption = new_value if caption is not None else original_caption
            poster_entities = new_entities if caption is not None else (source_message.get("caption_entities") or [])
            upload = {
                "chat_id": int(destination),
                "video": video_file,
                "cover": cover_id,
                "caption": str(poster_caption or "")[:1024],
            }
            if source_message.get("_auto_caption_above"):
                upload["show_caption_above_media"] = "true"
            if poster_entities:
                upload["caption_entities"] = json.dumps(poster_entities, ensure_ascii=False)
            markup = source_message.get("reply_markup")
            if isinstance(markup, dict) and markup.get("inline_keyboard"):
                upload["reply_markup"] = json.dumps(markup, ensure_ascii=False)

            if document_is_video:
                # Telegram won't let a document file_id be resent as a video.
                # Re-upload small documents as videos so the cover is applied.
                # The hosted Bot API cannot download files over its getFile limit;
                # report that limitation cleanly instead of crashing /change.
                safe_name = os.path.basename(str(document.get("file_name") or "video.mp4"))
                if safe_name in {"", ".", ".."}:
                    safe_name = "video.mp4"
                mime_type = str(document.get("mime_type") or "video/mp4")
                with tempfile.TemporaryDirectory(prefix="change-document-video-") as td:
                    source_path = os.path.join(td, safe_name)
                    try:
                        _download_cover(token, document.get("file_id"), source_path)
                    except Exception as exc:
                        description = str(exc)
                        if "file is too big" in description.lower():
                            errors.append(
                                "Source message {} cover: Telegram Bot API cannot download this document "
                                "(over the hosted 20 MB download limit). Send it as a Video, or use a "
                                "local Bot API server for large document uploads.".format(source_mid)
                            )
                        else:
                            errors.append("Source message {} cover download: {}".format(source_mid, description[:120]))
                        skipped += 1
                        break
                    with open(source_path, "rb") as source_file:
                        sent = receipt.send(source_mid, lambda: _telegram_http_post(
                            API.format(token) + "/sendVideo",
                            data={key: value for key, value in upload.items() if key != "video"},
                            files={"video": (safe_name, source_file, mime_type)},
                            timeout=300,
                        ).json())
            else:
                # Existing Telegram video file_ids can be reused directly.
                sent = receipt.send(source_mid, lambda: _telegram_http_post(
                    API.format(token) + "/sendVideo", data=upload, timeout=180).json())

            if sent and sent.get("ok"):
                replacement_mid = int((sent.get("result") or {}).get("message_id") or 0)
                if replacement_mid:
                    delivered_mid = replacement_mid
                    if dest_mid:
                        deleted = _telegram_with_retry(tg, "deleteMessage", {"chat_id": int(destination), "message_id": dest_mid})
                        if not deleted.get("ok"):
                            errors.append("Source message {}: updated video sent, but temporary copy could not be deleted; stopped here to preserve sequence".format(source_mid))
                            stop_after_current = True
                else:
                    errors.append("Source message {}: poster upload returned no message ID (stopped here to preserve sequence)".format(source_mid))
                    skipped += 1
                    break
            else:
                errors.append("Source message {} poster: {}".format(
                    source_mid, str((sent or {}).get("description") or "Poster upload failed")[:120]
                ))
                # Failed poster uploads must not count as completed messages.
                if dest_mid:
                    deleted = _telegram_with_retry(
                        tg, "deleteMessage", {"chat_id": int(destination), "message_id": dest_mid}
                    )
                    if not deleted.get("ok"):
                        errors.append("Source message {}: failed poster copy could not be removed".format(source_mid))
                skipped += 1
                break
        else:
            if caption is not None:
                receipt.save(phase="editing", copy_id=dest_mid)
                edited = _edit_copied_caption(
                    tg, destination, dest_mid, source_message, new_value, new_entities, source_mid, errors
                )
                if not edited:
                    # Never leave a source copy published when the requested
                    # caption/text change failed; remove it and report as skipped.
                    deleted = _telegram_with_retry(
                        tg, "deleteMessage", {"chat_id": int(destination), "message_id": dest_mid}
                    )
                    skipped += 1
                    if not deleted.get("ok"):
                        errors.append("Source message {}: caption failed and unchanged copy could not be removed".format(source_mid))
                    errors.append("Source message {}: stopped here to preserve sequence".format(source_mid))
                    break
            if cover_id and not video_file:
                errors.append("Source message {} poster: source is not a Telegram video message".format(source_mid))

        copied += 1
        if delivered_mid:
            delivered_message_ids.append(int(delivered_mid))
            receipt.save(phase="done", message_id=source_mid, copied=copied, copy_id=delivered_mid)
            if pin_state is not None and copied == 1:
                if delivery_pin.first(tg, pin_state, destination, delivered_mid) is not None:
                    receipt.save()
        if callable(progress_callback):
            try:
                progress_callback(copied, skipped, source_mid)
            except Exception as progress_exc:
                print("CHANGE PROGRESS CALLBACK ERROR: {}".format(progress_exc), flush=True)
                raise
        if stop_after_current:
            break
    return {"copied": copied, "skipped": skipped, "missing": missing, "ignored": ignored, "errors": errors, "message_ids": delivered_message_ids}


def _edit_copied_caption(tg, destination, dest_mid, source_message, value, entities, source_mid, errors):
    """Apply the requested text/caption and report whether Telegram accepted it."""
    if source_message.get("text") is not None:
        methods = ("editMessageText",)
    elif source_message.get("caption") is not None or any(
        source_message.get(field) for field in ("video", "document", "photo", "audio", "animation", "voice")
    ):
        methods = ("editMessageCaption",)
    else:
        # copyMessage doesn't return source metadata. Try both editable fields,
        # but never count an unchanged source copy as successfully processed.
        methods = ("editMessageCaption", "editMessageText")

    last = None
    for method in methods:
        key = "text" if method == "editMessageText" else "caption"
        payload = {"chat_id": int(destination), "message_id": int(dest_mid), key: value}
        entity_key = "entities" if method == "editMessageText" else "caption_entities"
        if entities:
            payload[entity_key] = entities
        if (source_message.get("reply_markup") or {}).get("inline_keyboard"):
            payload["reply_markup"] = source_message["reply_markup"]
        last = _telegram_with_retry(tg, method, payload)
        if last.get("ok") or "message is not modified" in str(last.get("description") or "").lower():
            return True
        description = str(last.get("description") or "").lower()
        if method == "editMessageCaption" and any(
            term in description for term in ("there is no caption", "message has no caption", "can't be edited", "message to edit not found")
        ):
            continue
        if len(methods) == 1 or method == methods[-1]:
            errors.append("Source message {} caption: {}".format(source_mid, str(last.get("description") or "Edit failed")[:120]))
            return False
    errors.append("Source message {} caption: {}".format(source_mid, str((last or {}).get("description") or "Edit failed")[:120]))
    return False

def _copy_multiple_quality_rounds(tg, uid, state, source_chat, first_id, last_id, destinations, token, source_messages=None, delivery_callback=None):
    """Consume a NEW source message for every quality output.

    One round contains up to one source message per selected quality. All
    outputs in that round share the same count ordinal. Each output is fanned
    out concurrently to every selected destination with identical content.
    The selected source list/range determines the work; no fixed round limit.
    """
    labels = ("480p", "720p", "1080p", "4K")
    first_stage = max(0, min(3, int(state.get("quality_start") or 0)))
    if state.get("quality_label"):
        labels = tuple(state["quality_label"] if i == first_stage else name for i, name in enumerate(labels))
    last_stage = max(first_stage, min(3, int(state.get("quality_final", 3))))
    stages = tuple(range(first_stage, last_stage + 1))
    destinations = list(dict.fromkeys(int(value) for value in destinations if value))
    if not destinations:
        return "Multiple Quality stopped: no destinations selected."

    ignored_sources = int(state.get("preflight_ignored") or 0)
    missing_sources = int(state.get("preflight_missing") or 0)
    scan_errors = []
    if source_messages is None:
        source_messages, scanned_missing, scanned_ignored, scan_errors = _collect_change_range_sources(
            tg, source_chat, first_id, last_id, uid,
            cover_required=bool(state.get("cover_id")),
        )
        missing_sources += scanned_missing
        ignored_sources += scanned_ignored
    eligible_sources = []
    for post in source_messages:
        if _change_message_eligible(post, cover_required=bool(state.get("cover_id"))):
            eligible_sources.append(post)
        else:
            ignored_sources += 1
    source_messages = eligible_sources
    total_sources = len(source_messages)
    source_items = iter(
        (int(post.get("_change_source_message_id") or post.get("message_id") or 0), post)
        for post in source_messages
    )

    queued = bool(state.get("change_task_id") and delivery_callback is None)
    base_count = int(state.get("count") or 0)
    if queued:
        ids = [int(post.get("_change_source_message_id") or post.get("message_id") or 0) for post in source_messages]
        if "change_quality_sources" in state:
            if ids != state["change_quality_sources"]:
                raise _ChangeQueueCheckpointFailed("The source range changed. Check the saved deliveries before resuming.")
            base_count = state["change_base_count"]
        else:
            state.update(change_quality_sources=ids, change_base_count=base_count)
            if not _queue_update_task(uid, state):
                raise _ChangeQueueCheckpointFailed("Could not save the source order. No outputs were sent.")
    round_total = (total_sources + len(stages) - 1) // len(stages)
    total_delivered = 0
    completed_rounds = 0
    errors = list(scan_errors)
    processed_outputs = 0

    for round_index in range(round_total):
        _check_process_cancelled()
        round_count = base_count + round_index + 1
        round_delivered = 0
        round_outputs = 0

        for quality_offset, stage in enumerate(stages):
            try:
                source_mid, post = next(source_items)
            except StopIteration:
                break
            _check_process_cancelled()
            if not source_mid:
                errors.append("Round {} {}: invalid source message ID".format(round_index + 1, labels[stage]))
                continue

            output_results = {}
            def _deliver_quality_output(destination):
                if queued:
                    cursor = state.get("change_delivery_cursors", {}).get(str(destination), {})
                    if source_mid <= cursor.get("message_id", 0):
                        return {"copied": 1, "errors": []}
                factory = state.get("checkpoint_for")
                checkpoint = factory(destination) if factory else None
                with telegram_limits.operation(check=getattr(tg, "check_worker", None), checkpoint=checkpoint):
                    return _send_quality_output(destination)

            def _send_quality_output(destination):
                _check_process_cancelled()
                try:
                    result = _copy_change_range(
                        tg, source_chat, source_mid, source_mid, int(destination),
                        state.get("caption"), state.get("entities") or [], base_count,
                        token=token, cover_id=state.get("cover_id"), metadata_chat_id=uid,
                        start_ordinal=round_count,
                        source_message_override=(dict(post, _auto_caption_above=True)
                                                 if state.get("auto_caption_above") else post),
                        quality_stage_override=stage,
                        pin_state=state if delivery_callback is None else None,
                        round_count=True,
                    )
                    if callable(delivery_callback):
                        for delivered_mid in result.get("message_ids") or []:
                            delivery_callback(int(destination), int(source_mid), int(delivered_mid), int(stage))
                    return result
                except (_ChangeQueueCheckpointFailed, _ChangeProcessCancelled):
                    raise
                except Exception as exc:
                    return {"copied": 0, "skipped": 1, "errors": [str(exc)]}
            # Parallel fan-out across destinations, but source+quality outputs
            # remain strictly sequential; the next source is not touched until
            # all destination deliveries for this output have completed.
            with ThreadPoolExecutor(max_workers=min(state.get("media_workers", 8), len(destinations))) as executor:
                futures = {executor.submit(copy_context().run, _deliver_quality_output, dest): dest for dest in destinations}
                for future in as_completed(futures):
                    output_results[futures[future]] = future.result()

            output_copied = sum(int(result.get("copied") or 0) for result in output_results.values())
            if queued and output_copied != len(destinations):
                raise _ChangeQueueCheckpointFailed(
                    f"Delivery stopped at source {source_mid}. Check the destination before resuming."
                )
            round_delivered += output_copied
            processed_outputs += 1
            if output_copied == len(destinations):
                round_outputs += 1
            for destination in destinations:
                result = output_results.get(destination) or {}
                for error in result.get("errors") or []:
                    errors.append("Destination {} / source {}: {}".format(destination, source_mid, error))

        total_delivered += round_delivered
        # Count variables advance once after each complete round attempt,
        # never between quality outputs inside that round.
        completed_rounds += 1
        state["count"] = base_count + completed_rounds

        _progress_prompt(
            tg, uid, state,
            "Multiple Quality round {}/{} complete.\nSource outputs: {}\nQualities: {}\nCount output: {}\nDeliveries this round: {}/{}".format(
                round_index + 1, round_total, round_outputs,
                " → ".join(labels[stage] for stage in stages),
                round_count, round_delivered,
                min(len(stages), total_sources - round_index * len(stages)) * len(destinations),
            ),
        )

    report = (
        "Multiple Quality complete.\n"
        "Source messages used: {}\n"
        "Deleted/unavailable ignored: {}\n"
        "Non-editable messages ignored: {}\n"
        "Rounds attempted: {}\n"
        "Rounds completed: {}\n"
        "Qualities per round: {}\n"
        "Destinations: {}\n"
        "Total deliveries: {}\n"
        "Count outputs: {}–{}"
    ).format(
        total_sources, missing_sources, ignored_sources, round_total, completed_rounds, len(stages),
        len(destinations), total_delivered,
        base_count + 1 if completed_rounds else base_count,
        base_count + completed_rounds,
    )
    if errors:
        report += "\nErrors: " + " | ".join(errors[:8])
    return report

def _begin_source_auto(tg, uid, state, incoming_mid=None):
    """Validate destinations and skip separate cover prompt when attached."""
    for destination_id in _FIXED_DESTINATIONS:
        allowed, reason = _bot_admin_check(tg, destination_id, require_post=True)
        if not allowed:
            _cleanup(tg, uid, state, incoming_mid)
            _STATES.pop(uid, None)
            tg("sendMessage", {"chat_id": uid, "text": "Configured destination {} permission check failed: {}. Add the bot as an admin with Post Messages permission, then run /change again.".format(destination_id, reason)})
            return True
    state["step"] = "source_auto"
    state["source_message_ids"] = []
    state["source_messages"] = []
    state["source_chat_id"] = None
    _cleanup(tg, uid, state, incoming_mid)
    _progress_prompt(tg, uid, state, "SOURCE MESSAGES\nForward the FIRST and LAST message from the same source chat for automatic Range processing. Direct (non-forwarded) posts automatically process One by One. Use /cancel to stop.", {"remove_keyboard": True})
    return True


def _run_change_task_queue(uid, tg, is_admin, admin_ids):
    """Run saved /change ranges sequentially, keeping each task's panel as its report."""
    queue_count = _queue_count(uid)
    if queue_count is None:
        tg("sendMessage", {"chat_id": int(uid), "text": "Queue storage is unavailable. No /change task was started; check MongoDB and retry."})
        return
    if not queue_count:
        tg("sendMessage", {"chat_id": int(uid), "text": "No saved /change tasks. Start /change again."})
        return
    collection = _queue_collection()
    try:
        record = (collection.find_one({"_id": str(int(uid))}) or {}) if collection is not None else {}
    except Exception as exc:
        print(f"CHANGE QUEUE START READ ERROR uid={uid}: {exc}", flush=True)
        tg("sendMessage", {"chat_id": int(uid), "text": "MongoDB could not read the /change queue status. No task was started; check MongoDB and retry."})
        return
    total = max(queue_count, int(record.get("total_count") or queue_count))
    if not _queue_set_status(uid, running=True, total_count=total):
        tg("sendMessage", {"chat_id": int(uid), "text": "Could not mark the /change queue as running in MongoDB. No task was started; check MongoDB and retry."})
        return
    _TASK_QUEUE_RUNNING.add(int(uid))
    try:
        while True:
            remaining = _queue_count(uid)
            if remaining is None:
                tg("sendMessage", {"chat_id": int(uid), "text": "Queue storage became unavailable. Remaining tasks are still saved in MongoDB."})
                break
            if not remaining:
                _queue_clear(uid)
                break
            saved = _queue_peek(uid)
            if saved is None:
                tg("sendMessage", {"chat_id": int(uid), "text": "MongoDB could not load the next /change task. Remaining tasks were left saved."})
                break
            task = dict(saved)
            task["change_task_id"] = str(task.get("change_task_id") or secrets.token_hex(12))
            task["change_delivery_cursors"] = dict(task.get("change_delivery_cursors") or {})
            task.pop("change_task_failed", None)
            index = total - remaining + 1
            task.update({
                "step": "source_last", "queue_mode": False,
                "bot_messages": [], "count": int(task.get("count") or 0),
            })
            task.pop("destination_prompt_message_id", None)
            if not _queue_update_task(uid, task) or not _queue_set_status(
                uid, running=True, active_task_id=task["change_task_id"], total_count=total,
            ):
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "Could not persist the /change queue before processing. No task was started; check MongoDB and retry.",
                    "reply_markup": {"remove_keyboard": True},
                })
                break
            report_mid = int(saved.get("change_report_message_id") or 0)
            if not report_mid:
                initial = tg("sendMessage", {
                    "chat_id": int(uid), "text": "Task {} of {}: Processing...".format(index, total),
                    "reply_markup": {"remove_keyboard": True},
                })
                if initial.get("ok"):
                    report_mid = int((initial.get("result") or {}).get("message_id") or 0)
            if not report_mid:
                _queue_set_status(uid, running=False, active_task_id="")
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "Could not create or restore the /change process report panel. The task remains saved and was not started.",
                    "reply_markup": {"remove_keyboard": True},
                })
                break
            task["change_report_message_id"] = report_mid
            if not _queue_update_task(uid, task):
                _queue_set_status(uid, running=False, active_task_id="")
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "Could not save the /change report reference before processing. No task was started; check MongoDB and retry.",
                    "reply_markup": {"remove_keyboard": True},
                })
                break
            task["progress_message_id"] = report_mid
            task["bot_messages"] = [report_mid]
            _STATES[int(uid)] = task
            report = {"text": "Task {} of {} processing...".format(index, total), "message_id": report_mid}
            def task_tg(method, payload=None):
                payload = dict(payload or {})
                if method in {"sendMessage", "editMessageText"} and payload.get("chat_id") == uid and payload.get("text") and report.get("message_id"):
                    report["text"] = str(payload.get("text"))
                    # The queue wrapper turns all setup/progress/report sends into
                    # edits of this task's single persistent panel.
                    edit_payload = dict(payload)
                    edit_payload["reply_markup"] = {"inline_keyboard": []}
                    edit_payload["chat_id"] = int(uid)
                    edit_payload["message_id"] = int(report["message_id"])
                    return tg("editMessageText", edit_payload)
                return tg(method, payload)
            task_tg.check_worker = getattr(tg, "check_worker", None)
            if task.get("change_report_completed"):
                if not _queue_pop(uid, task["change_task_id"]):
                    _queue_set_status(uid, running=False, active_task_id="")
                    tg("sendMessage", {
                        "chat_id": int(uid),
                        "text": "The /change report was already completed, but MongoDB could not advance the queue. The report was left unchanged.",
                    })
                    break
                continue
            if task.get("change_report_pending"):
                try:
                    _complete_change_task_report(
                        task_tg, uid, task, task.get("change_report_text") or "",
                    )
                except _ChangeQueueCheckpointFailed as exc:
                    _queue_set_status(uid, running=False, active_task_id="")
                    tg("sendMessage", {"chat_id": int(uid), "text": str(exc)})
                    break
                if not _queue_pop(uid, task["change_task_id"]):
                    _queue_set_status(uid, running=False, active_task_id="")
                    tg("sendMessage", {
                        "chat_id": int(uid),
                        "text": "The /change report was completed, but MongoDB could not advance the queue. The report was left unchanged.",
                    })
                    break
                continue
            synthetic = {
                "message_id": 0,
                "from": {"id": int(uid)},
                "chat": {"id": int(uid), "type": "private"},
                "forward_origin": {
                    "type": "channel",
                    "chat": {"id": int(task.get("source_chat_id") or 0), "type": "channel"},
                    "message_id": int(task.get("source_last_id") or 0),
                },
            }
            try:
                handle_message(synthetic, task_tg, is_admin, admin_ids)
            except _ChangeProcessCancelled:
                raise
            except Exception as exc:
                task["change_task_failed"] = True
                report["text"] = "Task {} failed: {}".format(index, str(exc)[:250])
                if report.get("message_id"):
                    tg("editMessageText", {"chat_id": int(uid), "message_id": int(report["message_id"]), "text": report["text"]})
                else:
                    tg("sendMessage", {"chat_id": int(uid), "text": report["text"]})
            if task.get("change_task_failed"):
                _queue_update_task(uid, task)
                _queue_set_status(uid, running=False, active_task_id="")
                break
            if not task.get("change_report_completed"):
                task["change_task_failed"] = True
                _queue_update_task(uid, task)
                _queue_set_status(uid, running=False, active_task_id="")
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "The /change task returned without a saved final report. Its task and delivery cursor remain in MongoDB for review; the queue was paused.",
                })
                break
            if not _queue_pop(uid, task["change_task_id"]):
                _queue_set_status(uid, running=False, active_task_id="")
                tg("sendMessage", {
                    "chat_id": int(uid),
                    "text": "The task report is complete, but MongoDB could not advance the /change queue. The completed task remains saved; inspect its report before retrying to avoid duplicates.",
                    "reply_markup": {"remove_keyboard": True},
                })
                break
    finally:
        _TASK_QUEUE_RUNNING.discard(int(uid))
        _STATES.pop(int(uid), None)


def _offer_change_queue_recovery(tg, uid, task, queue_count, active_task_id):
    task = dict(task or {})
    routes = task.get("destination_ids") or _FIXED_DESTINATIONS
    if not routes:
        tg("sendMessage", {"chat_id": uid, "text": "Saved Change queue kept. Complete /change_settings before resuming."})
        return False
    completed_report = bool(task.get("change_report_completed"))
    report_mid = int(task.get("change_report_message_id") or 0)
    blocked = (not completed_report and not task.get("change_report_pending") and (
        (bool(active_task_id) and task.get("multiple_quality") and "change_quality_sources" not in task)
        or any(c.get("phase") == "sending" for c in (task.get("change_delivery_cursors") or {}).values())
    ))
    state = {
        "step": "queue_confirm",
        "count": int(task.get("count") or 0),
        "bot_messages": [],
        "destination_ids": list(routes),
        "destination_id": routes[0],
        "queue_mode": True,
        "queue_recovery_pending": True,
        "queue_recovery_blocked": blocked,
        "change_recovery_separate_panel": not report_mid,
        "change_report_completed": completed_report,
        "change_task_id": str(task.get("change_task_id") or ""),
        "progress_message_id": report_mid,
    }
    if state["progress_message_id"]:
        state["bot_messages"] = [state["progress_message_id"]]
    rows = []
    if not blocked:
        rows.append([{"text": "Cᴏɴᴛɪɴᴜᴇ", "callback_data": "change:queue:continue"}])
    rows.append([{"text": "Cʟᴇᴀʀ Qᴜᴇᴜᴇ", "callback_data": "change:queue:clear"}])
    message = (
        "Automatic replay is disabled because the delivery could not be verified. Check the destination before clearing the queue."
        if blocked
        else "Recovered {} saved /change tasks in order. Continue to resume the saved queue, or clear it.".format(queue_count)
    )
    _STATES[int(uid)] = state
    if completed_report and report_mid:
        result = tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": report_mid,
                                               "reply_markup": {"inline_keyboard": rows}})
    else:
        result = _progress_prompt(tg, int(uid), state, message, {"inline_keyboard": rows})
    if not result or not result.get("ok"):
        _STATES.pop(int(uid), None)
        return False
    return True


def recover_queued_tasks(tg, is_admin, admin_ids):
    """Offer one explicit Continue/Clear choice for each saved queue at startup."""
    collection = _queue_collection()
    if collection is None:
        return
    for uid in sorted({int(value) for value in admin_ids if int(value) > 0}):
        if not is_admin(uid) or uid in _TASK_QUEUE_RUNNING:
            continue
        existing_state = _STATES.get(uid)
        if existing_state:
            if existing_state.get("queue_recovery_pending"):
                continue
            continue
        try:
            record = collection.find_one({"_id": str(uid)}) or {}
        except Exception as exc:
            print(f"CHANGE QUEUE STARTUP RECOVERY READ ERROR uid={uid}: {exc}", flush=True)
            continue
        queue_count = _queue_count(uid)
        if queue_count is None:
            print(f"CHANGE QUEUE STARTUP RECOVERY UNAVAILABLE uid={uid}", flush=True)
            continue
        if not queue_count:
            print(f"CHANGE QUEUE STARTUP RECOVERY EMPTY uid={uid}", flush=True)
            continue
        head = _queue_peek(uid)
        if head is None:
            print(f"CHANGE QUEUE STARTUP RECOVERY HEAD MISSING uid={uid}", flush=True)
            continue
        active_task_id = str(record.get("active_task_id") or "")
        if active_task_id and str(head.get("change_task_id") or "") != active_task_id:
            print(f"CHANGE QUEUE STARTUP RECOVERY MISMATCH uid={uid}", flush=True)
            continue
        if not _offer_change_queue_recovery(tg, uid, head, queue_count, active_task_id):
            print(f"CHANGE QUEUE STARTUP RECOVERY PROMPT FAILED uid={uid}", flush=True)


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    if command == "/change":
        print(f"CHANGE HANDLER ENTER uid={uid} chat={cid} type={chat.get('type')} admin_list_match={uid in admin_ids} is_admin={bool(is_admin(uid))}", flush=True)
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            reason = "private_chat_required" if chat.get("type") != "private" else "admin_id_not_authorized"
            print(f"CHANGE BLOCKED uid={uid} reason={reason}", flush=True)
            if chat.get("type") == "private" and cid:
                tg("sendMessage", {"chat_id": cid, "text": "⛔ Only configured admins can use /change. Verify this Telegram ID in ADMIN_ID/ADMIN_IDS."})
            return True
        if not _FIXED_DESTINATIONS:
            tg("sendMessage", {"chat_id": uid, "text": "Set processing destinations in /change_settings."})
            return True
        with _LOCK:
            if command == "/change" and uid in _TASK_QUEUE_RUNNING:
                tg("sendMessage", {"chat_id": uid, "text": "A /change queue is already processing. Its saved queue and report panels were left unchanged."})
                _delete(tg, cid, mid)
                return True
            if command == "/change" and (_STATES.get(uid) or {}).get("queue_recovery_pending"):
                _delete(tg, cid, mid)
                return True
            if command == "/change" and _queue_collection() is None:
                tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. /change was not started; check MongoDB and retry."})
                _delete(tg, cid, mid)
                return True
            prev = _STATES.pop(uid, None)
            if prev:
                _cleanup(tg, uid, prev)
            if command == "/change":
                queue_count = _queue_count(uid)
                if queue_count is None:
                    tg("sendMessage", {"chat_id": uid, "text": "Queue storage is unavailable. /change was not started; check MongoDB and retry."})
                    _delete(tg, cid, mid)
                    return True
                if queue_count:
                    head = _queue_peek(uid)
                    if head is None:
                        tg("sendMessage", {"chat_id": uid, "text": "MongoDB could not load the first saved /change task. The queue is unchanged; check MongoDB and retry."})
                        _delete(tg, cid, mid)
                        return True
                    recovery_notice = ""
                    if head.get("change_report_message_id"):
                        recovery_notice = (
                            " This task has a saved report. If delivery was interrupted, "
                            "inspect it before Start. Retrying the source range may repeat messages already delivered."
                        )
                    state = {
                        "step": "queue_confirm",
                        "count": 0,
                        "bot_messages": [],
                        "destination_ids": list(_FIXED_DESTINATIONS),
                        "destination_id": _FIXED_DESTINATIONS[0],
                        "queue_mode": True,
                    }
                    _STATES[uid] = state
                    markup = {"inline_keyboard": [[
                        {"text": "Start", "callback_data": "change:queue:start"},
                    ]]}
                    _progress_prompt(
                        tg, uid, state,
                        "Recovered {} saved /change tasks in their original order. Send the next caption to add a task, or tap Start to resume.{}".format(
                            queue_count, recovery_notice,
                        ),
                        markup,
                    )
                    _delete(tg, cid, mid)
                    return True
            state = {
                "step": "caption", "count": 0, "bot_messages": [],
                "caption": None, "entities": [],
                "destination_ids": list(_FIXED_DESTINATIONS),
                "destination_id": _FIXED_DESTINATIONS[0],
                "queue_mode": command == "/change",
            }
            _STATES[uid] = state
            prompt = "<i>Send the new caption. Variables: {count} for numbering, {quality} for quality, {qualityd} for quality with labels like 480p [SD]. Then choose a video cover and One by One or Range. Use /cancel to stop.</i>"
            # Send plain text here: the old hand-counted entity offsets overlapped,
            # which can make Telegram reject the entire /change prompt.
            result = tg("sendMessage", {"chat_id": uid, "text": prompt, "parse_mode": "HTML", "_bypass_active_panel_router": True})
            if result.get("ok"):
                p_mid = int((result.get("result") or {}).get("message_id") or 0)
                if p_mid:
                    state["progress_message_id"] = p_mid
                    state["bot_messages"].append(p_mid)
            else:
                print(f"CHANGE PROMPT FAILED admin={uid}: {result}", flush=True)
            _delete(tg, cid, mid)
        return True

    if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
        return False
    with _LOCK:
        state = _STATES.get(uid)
        if command == "/cancel" and msg.get("superseding_workflow"):
            if uid in _TASK_QUEUE_RUNNING:
                return True
            if state:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
            return True
        if not state:
            return False
        if command == "/cancel" or text.lower() == "cancel":
            queue_cleared = not (state.get("queue_mode") or state.get("change_task_id")
                                 or uid in _TASK_QUEUE_RUNNING) or _queue_clear(uid)
            _cleanup(tg, uid, state, mid, keep_progress=False)
            _STATES.pop(uid, None)
            text = (
                "Change cancelled."
                if queue_cleared
                else "Change cancelled, but MongoDB could not clear the saved /change queue. Its tasks remain saved; check the database before retrying."
            )
            tg("sendMessage", {"chat_id": uid, "text": text})
            return True
        if state["step"] == "caption":
            caption = msg.get("text") or msg.get("caption")
            entities = msg.get("entities") or msg.get("caption_entities") or []
            embedded_cover = _cover_id(msg)
            if not isinstance(caption, str):
                _prompt(tg, uid, state, "<b><u>✍️ CAPTION</u></b>\n\n<i>Send caption (poster included is okay), or None to keep current caption.</i>")
                _delete(tg, cid, mid)
                return True
            if caption.strip().lower() == "none":
                state["caption"] = None
                state["entities"] = []
            else:
                if not caption.strip() or len(caption) > 1024:
                    _prompt(tg, uid, state, "⚠️ Caption must be 1–1024 characters. Send a valid caption, or send none to keep the current caption.")
                    _delete(tg, cid, mid)
                    return True
                _, count_error = _count_start(caption)
                if count_error:
                    _prompt(tg, uid, state, "⚠️ " + count_error + " Please correct the caption.")
                    _delete(tg, cid, mid)
                    return True
                state["caption"] = caption
                state["entities"] = [dict(e) for e in entities]
                state["count"] = 0
            if embedded_cover:
                state["cover_id"] = embedded_cover
                state["cover_is_photo"] = bool(msg.get("photo"))
            if state.get("caption") is not None and _quality_pattern().search(state["caption"]):
                state["step"] = "quality_mode"
                _cleanup(tg, uid, state, mid)
                _quality_mode_prompt(tg, uid, state)
                return True
            state["quality_shift"] = 0
            state["quality_count"] = 0
            if embedded_cover:
                # Use attached poster directly; no separate cover prompt.
                return _begin_source_auto(tg, uid, state, mid)
            if state.get("cover_id"):
                return _begin_source_auto(tg, uid, state, mid)
            state["step"] = "cover"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "<b><u>🖼 COVER IMAGE</u></b>\n\n<i>Send a new cover image as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the original cover. Covers apply to video messages only. Change at least one field.</i>")
            return True
        if state.get("step") == "queue_confirm":
            if state.get("queue_recovery_pending"):
                _delete(tg, cid, mid)
                return True
            choice = text.strip().lower()
            if choice in {"start", "done"}:
                progress_mid = int(state.get("progress_message_id") or 0)
                _cleanup(tg, uid, state, mid if mid != progress_mid else None)
                if progress_mid and mid != progress_mid and not state.get("saved_report"):
                    _delete(tg, uid, progress_mid)
                _STATES.pop(uid, None)
                _run_change_task_queue(uid, tg, is_admin, admin_ids)
                return True
            if command:
                return False
            caption = msg.get("text") or msg.get("caption")
            if not isinstance(caption, str) or not caption.strip():
                _progress_prompt(tg, uid, state, "Send the next task caption directly, or tap Start to run the saved tasks.")
                _delete(tg, cid, mid)
                return True
            queue_count = _queue_count(uid)
            if queue_count is None:
                _progress_prompt(tg, uid, state, "Queue storage is unavailable. Saved tasks were not changed; check MongoDB and retry.")
                _delete(tg, cid, mid)
                return True
            if queue_count >= 100:
                _progress_prompt(tg, uid, state, "Maximum 100 tasks reached. Tap Start to process the saved queue.")
                _delete(tg, cid, mid)
                return True
            progress_mid = int(state.get("progress_message_id") or 0)
            if state.get("saved_report"):
                tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": progress_mid,
                                               "reply_markup": {"inline_keyboard": []}})
                progress_mid = 0
            fresh = {
                "step": "caption", "count": 0,
                "caption": None, "entities": [],
                "destination_ids": list(_FIXED_DESTINATIONS),
                "destination_id": _FIXED_DESTINATIONS[0],
                "queue_mode": True,
                "progress_message_id": progress_mid,
                "bot_messages": [],
            }
            _STATES[uid] = fresh
            fresh["task_number"] = queue_count + 1
            return handle_message(msg, tg, is_admin, admin_ids)

        if state["step"] == "quality_mode":
            choice = text.strip().lower()
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            if choice in {"batch", "fixed quality"}:
                state["multiple_quality"] = False
                state["step"] = "batch_start"
                _cleanup(tg, uid, state, mid)
                _batch_start_prompt(tg, uid, state)
                return True
            if choice in {"multiple", "multiple qualities"}:
                state["multiple_quality"] = True
                state["step"] = "quality_start"
                _cleanup(tg, uid, state, mid)
                _quality_start_prompt(tg, uid, state)
                return True
            _quality_mode_prompt(tg, uid, state)
            _delete(tg, cid, mid)
            return True
        if state["step"] == "batch_start":
            choice = text.strip().lower()
            if choice in {"default", "dᴇғᴀᴜʟᴛ"}:
                state["quality_start"] = 0
                state["quality_final"] = 2
                state["quality_count"] = 0
                state["quality_shift"] = 0
                state["multiple_quality"] = False
                state["step"] = "quality_shift"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "Default quality selected: 480p → 1080p. How many messages should be sent in each quality batch? Enter a positive whole number.", {"remove_keyboard": True})
                return True
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            starts = {"480p": 0, "720p": 1, "1080p": 2, "4k": 3}
            if choice not in starts:
                _batch_start_prompt(tg, uid, state)
                _delete(tg, cid, mid)
                return True
            state["quality_start"] = starts[choice]
            state["step"] = "batch_final"
            _cleanup(tg, uid, state, mid)
            _batch_final_prompt(tg, uid, state)
            return True
        if state["step"] == "batch_final":
            choice = text.strip().lower()
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            finals = {"480p": 0, "720p": 1, "1080p": 2, "4k": 3}
            start = int(state.get("quality_start") or 0)
            if choice not in finals or finals[choice] < start:
                _batch_final_prompt(tg, uid, state)
                _delete(tg, cid, mid)
                return True
            state["quality_final"] = finals[choice]
            state["quality_count"] = 0
            state["quality_shift"] = 0
            state["multiple_quality"] = False
            if finals[choice] > start:
                state["step"] = "quality_shift"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "How many messages should be sent in each quality batch? Enter a positive whole number.")
                return True
            if state.get("cover_id"):
                return _begin_source_auto(tg, uid, state, mid)
            state["step"] = "cover"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "<b><u>🖼 COVER IMAGE</u></b>\n\n<i>Send a new cover image as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the original cover. Covers apply to video messages only.</i>")
            return True
        if state["step"] == "quality_start":
            choice = text.strip().lower()
            if choice in {"default", "dᴇғᴀᴜʟᴛ"}:
                state["quality_start"] = 0
                state["quality_final"] = 2
                state["quality_count"] = 0
                state["quality_shift"] = 0
                state["multiple_quality"] = True
                if state.get("cover_id"):
                    return _begin_source_auto(tg, uid, state, mid)
                state["step"] = "cover"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "<b><u>🖼 COVER IMAGE</u></b>\n\n<i>Default quality selected: 480p → 1080p. Send a new cover image as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the original cover. Covers apply to video messages only.</i>")
                return True
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            starts = {"480p": 0, "720p": 1, "1080p": 2, "4k": 3}
            if choice not in starts:
                _quality_start_prompt(tg, uid, state)
                _delete(tg, cid, mid)
                return True
            state["quality_start"] = starts[choice]
            state["step"] = "quality_final"
            _cleanup(tg, uid, state, mid)
            _quality_final_prompt(tg, uid, state)
            return True
        if state["step"] == "quality_final":
            choice = text.strip().lower()
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            finals = {"480p": 0, "720p": 1, "1080p": 2, "4k": 3}
            if choice not in finals or finals[choice] < int(state.get("quality_start") or 0):
                _quality_final_prompt(tg, uid, state)
                _delete(tg, cid, mid)
                return True
            state["quality_final"] = finals[choice]
            state["quality_count"] = 0
            state["quality_shift"] = 0
            # Explicit Multiple Qualities mode stays active even for a single-stage range.
            state["multiple_quality"] = True
            if state.get("cover_id"):
                return _begin_source_auto(tg, uid, state, mid)
            state["step"] = "cover"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "<b><u>🖼 COVER IMAGE</u></b>\n\n<i>Send a new cover image as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the original cover. Covers apply to video messages only. Selected quality rounds process every selected source post.</i>")
            return True
        if state["step"] == "quality_shift":
            if text.strip().lower() in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            try:
                shift = int(text)
                if shift <= 0:
                    raise ValueError()
            except (TypeError, ValueError):
                _prompt(tg, uid, state, "Please enter a positive whole number. Example: 10.")
                _delete(tg, cid, mid)
                return True
            state["quality_shift"] = shift
            state["quality_count"] = 0
            if state.get("cover_id"):
                # Caption-attached poster remains the selected cover after the
                # quality-shift batch count is configured; never prompt again.
                return _begin_source_auto(tg, uid, state, mid)
            state["step"] = "cover"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "<b><u>🖼 COVER IMAGE</u></b>\n\n<i>Send a new cover image as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the original cover. Covers apply to video messages only. Change at least one field.</i>")
            return True
        if state["step"] == "cover":
            cover_id = _cover_id(msg)
            if text.lower() == "none":
                cover_id = None
            elif not cover_id:
                _prompt(tg, uid, state, "🖼 Send a cover as Photo or File/Document (JPG, PNG, WEBP), or send None to keep the current cover.")
                _delete(tg, cid, mid)
                return True
            if state.get("caption") is None and not cover_id:
                _prompt(tg, uid, state, "⚠️ No changes selected. Provide a new caption or a cover image to continue.")
                _delete(tg, cid, mid)
                return True
            state["cover_id"] = cover_id
            state["cover_is_photo"] = bool(msg.get("photo"))
            for destination_id in state.get("destination_ids") or _FIXED_DESTINATIONS:
                allowed, reason = _bot_admin_check(tg, destination_id, require_post=True)
                if not allowed:
                    _cleanup(tg, uid, state, mid)
                    _STATES.pop(uid, None)
                    tg("sendMessage", {
                        "chat_id": uid,
                        "text": "Configured destination {} permission check failed: {}. Add the bot as an admin with Post Messages permission, then run /change again.".format(destination_id, reason),
                    })
                    return True
            state["step"] = "source_auto"
            state["source_message_ids"] = []
            state["source_messages"] = []
            state["source_chat_id"] = None
            _cleanup(tg, uid, state, mid)
            _progress_prompt(tg, uid, state, "SOURCE MESSAGES\nForward the FIRST and LAST message from the same source chat for automatic Range processing. Direct (non-forwarded) posts automatically process One by One. Use /cancel to stop.", {"remove_keyboard": True})
            return True
        if state["step"] == "destination":
            if text.strip().lower() == "cancel":
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True

            try:
                shared_chat = _destination_picker.selection(tg, uid, state, msg)
            except ValueError as exc:
                tg("sendMessage", {"chat_id": uid, "text": str(exc)})
                return True
            request_id = int(shared_chat.get("request_id") or 0)
            if text.strip().lower() == "confirm":
                destinations = list(dict.fromkeys(state.get("destination_ids") or []))
                if not destinations:
                    _destination_prompt(tg, uid, state, "Select at least one destination first.")
                    _delete(tg, cid, mid)
                    return True
                if not _destination_picker.dismiss(tg, uid, state):
                    return True
                state["destination_ids"] = destinations
                state["destination_id"] = destinations[0]
                state["step"] = "mode"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state,
                    "<b><u>📍 MESSAGE SELECTION</u></b>\n\n"
                    "<i>One by One processes each message immediately in sequence; no /done needed. "
                    "Range copies every message between the first and last message from the same source chat. "
                    "Bot must be an admin in source and destination chats.</i>",
                    {"inline_keyboard": [[
                        {"text": "One by One", "callback_data": "change:mode:one-by-one"},
                        {"text": "Range", "callback_data": "change:mode:range"},
                    ]]})
                return True

            kind = _destination_picker.selected_kind(state, request_id)
            selected = shared_chat.get("chat_id")
            if kind is None or selected is None:
                _destination_prompt(tg, uid, state, "Choose CHANNEL or GROUP. Add up to 10 destinations, then tap CONFIRM.")
                _delete(tg, cid, mid)
                return True
            try:
                selected = int(selected)
            except (TypeError, ValueError):
                selected = 0
            destinations = state.setdefault("destination_ids", [])
            if not selected:
                _destination_prompt(tg, uid, state, "Telegram returned an invalid destination. Select it again.")
                _delete(tg, cid, mid)
                return True
            if selected in destinations:
                _destination_prompt(tg, uid, state, "Destination already added. Select another or tap CONFIRM.")
                _delete(tg, cid, mid)
                return True
            if len(destinations) >= 10:
                _destination_prompt(tg, uid, state, "Maximum 10 destinations reached. Tap CONFIRM to continue.")
                _delete(tg, cid, mid)
                return True
            info = tg("getChat", {"chat_id": selected})
            chat_data = (info.get("result") or {}) if info.get("ok") else {}
            if not info.get("ok"):
                _destination_prompt(tg, uid, state, "Telegram could not access this destination: " + str(info.get("description") or "unknown error"))
                _delete(tg, cid, mid)
                return True
            actual = str(chat_data.get("type") or "")
            if (kind == "channel" and actual != "channel") or (kind == "group" and actual not in {"group", "supergroup"}):
                _destination_prompt(tg, uid, state, "Please select a valid " + kind + " destination.")
                _delete(tg, cid, mid)
                return True
            allowed, reason = _bot_admin_check(tg, selected, require_post=True)
            if not allowed:
                _destination_prompt(tg, uid, state, "Destination permission failed: " + reason + " Add the bot as an admin with Post Messages permission.")
                _delete(tg, cid, mid)
                return True
            destination_title = str(chat_data.get("title") or chat_data.get("username") or kind.title())
            destinations.append(selected)
            state.setdefault("destination_names", []).append({"id": int(selected), "title": destination_title})
            if mid:
                _delete(tg, cid, mid)
            _destination_prompt(tg, uid, state, "Added " + destination_title + ". Select more destinations or tap CONFIRM. ({}/10)".format(len(destinations)))
            return True

        if state.get("step") == "mode":
            choice = text.strip().lower()
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": uid, "text": "Change cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            if choice == "range":
                state["selection_mode"] = "range"
                state["step"] = "source_first"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "<b><u>📍 SOURCE RANGE</u></b>\n\n<i>Forward the FIRST message or paste its Telegram link. Then forward the LAST message or paste its link from the SAME source chat. Every message ID between them is processed in order. If a message is deleted or unavailable, processing stops there rather than silently skipping ahead. Use /cancel to stop.</i>", {"remove_keyboard": True})
                return True
            if choice in {"one by one", "one-by-one", "one by one message", "onebyone"}:
                if state.get("queue_mode"):
                    _prompt(tg, uid, state, "Multiple-task queue uses the FIRST/LAST Range workflow. Please choose Range.")
                    _delete(tg, cid, mid)
                    return True
                print(f"CHANGE MODE SELECTED uid={uid} choice={choice!r}", flush=True)
                state["selection_mode"] = "one_by_one"
                state["step"] = "source_one_by_one"
                state["source_message_ids"] = []
                state["source_messages"] = []
                state["source_chat_id"] = None
                _cleanup(tg, uid, state, mid)
                prompt_result = _progress_prompt(
                    tg, uid, state,
                    "SOURCE MESSAGES\nSend posts one by one. Each post is processed completely before the next post, in the same order you send them.\n" + _quality_progress(state) + "\nNo /done needed. Use /cancel to stop.",
                    {"remove_keyboard": True},
                )
                if not prompt_result.get("ok"):
                    print(f"CHANGE ONE-BY-ONE PROMPT ERROR uid={uid}: {prompt_result}", flush=True)
                    fallback_text = "SOURCE MESSAGES\n\nSend each post directly or forward it here. Each post is processed completely in sequence; no /done is needed."
                    fallback = tg("sendMessage", {"chat_id": uid, "text": fallback_text + " Use /cancel to stop.", "reply_markup": {"remove_keyboard": True}})
                    print(f"CHANGE ONE-BY-ONE FALLBACK uid={uid}: {fallback}", flush=True)
                return True
            print(f"CHANGE MODE UNKNOWN uid={uid} choice={choice!r}", flush=True)
            _prompt(tg, uid, state, "Please select One by One or Range using the buttons below.")
            _delete(tg, cid, mid)
            return True

        if state.get("step") == "source_auto":
            source_chat, source_mid = _forwarded_source_message(msg, tg)
            if not source_chat or not source_mid:
                if state.get("queue_mode"):
                    _progress_prompt(tg, uid, state, "Queue tasks need a forwarded FIRST and LAST message from the source chat. Please forward the FIRST message.")
                    _delete(tg, cid, mid)
                    return True
                state["step"] = "source_one_by_one"
                state["selection_mode"] = "one_by_one"
                state["source_message_ids"] = []
                state["source_messages"] = []
                state["source_chat_id"] = None
                return handle_message(msg, tg, is_admin, admin_ids)
            allowed, reason = _bot_admin_check(tg, source_chat)
            if not allowed:
                _prompt(tg, uid, state, "Source permission failed: " + reason)
                _delete(tg, cid, mid)
                return True
            state["source_chat_id"] = int(source_chat)
            state["source_first_id"] = int(source_mid)
            state["step"] = "source_last"
            _cleanup(tg, uid, state, mid)
            _progress_prompt(tg, uid, state, "<i>FIRST forward saved. Now forward the LAST message from the same chat; the range will be saved for Start.</i>")
            return True

        if state.get("step") == "source_one_by_one":
            # Accept either a message forwarded into this private chat or content
            # sent directly by the admin. In both cases, copy the received message
            # from this private chat to the selected destination(s).
            if mid in state.setdefault("source_message_ids", []):
                _delete(tg, cid, mid)
                return True
            if command == "/done":
                _delete(tg, cid, mid)
                _progress_prompt(tg, uid, state, "One by One is automatic. Posts process as you send them; no /done is needed.\n" + _quality_progress(state))
                return True
            if not _change_message_eligible(msg, cover_required=bool(state.get("cover_id"))):
                _delete(tg, uid, mid)
                _progress_prompt(tg, uid, state, "Ignored: this message cannot receive the selected caption/cover.\nSend the next post; processing continues automatically.")
                return True
            token = os.getenv("BOT_TOKEN", "").strip()
            if not token:
                _prompt(tg, uid, state, "BOT_TOKEN is missing; messages cannot be changed. Your original message is kept.")
                return True
            caption = state.get("caption")
            entities = state.get("entities") or []
            destinations = list(dict.fromkeys(state.get("destination_ids") or [state["destination_id"]]))
            total_copied = 0
            total_missing = 0
            total_ignored = 0
            total_errors = []
            # One incoming Telegram message ID must produce exactly one
            # destination post. In Multiple mode, distribute selected qualities
            # across successive incoming posts instead of duplicating one source
            # post once per quality.
            multiple_quality = bool(state.get("multiple_quality"))
            quality_start = max(0, min(3, int(state.get("quality_start") or 0)))
            quality_final = max(quality_start, min(3, int(state.get("quality_final", 3))))
            multiple_stages = max(1, quality_final - quality_start + 1)
            multiple_position = max(0, int(state.get("multiple_quality_position") or 0))
            quality_stage = quality_start + (multiple_position % multiple_stages) if multiple_quality else None
            # Multiple mode advances its count only after a full quality cycle.
            multiple_round_ordinal = int(state.get("count") or 0) + 1
            _progress_prompt(
                tg, uid, state,
                "Processing this post once for {} destination(s){}...".format(
                    len(destinations),
                    " at {} quality".format(("480p", "720p", "1080p", "4K")[quality_stage]) if quality_stage is not None else ""
                )
            )
            for destination in destinations:
                _check_process_cancelled()
                outcome = _copy_change_range(
                    tg, cid, mid, mid, int(destination),
                    caption, entities, int(state.get("count") or 0), token=token,
                    pin_state=state,
                    cover_id=state.get("cover_id"), metadata_chat_id=uid,
                    start_ordinal=(
                        (int(state.get("quality_count") or 0) % max(1, int(state.get("quality_shift") or 1))) + 1
                        if state.get("quality_shift")
                        else multiple_round_ordinal if multiple_quality
                        else int(state.get("count") or 0) + 1
                    ),
                    source_message_override=msg,
                    quality_shift=int(state.get("quality_shift") or 0),
                    quality_start=int(state.get("quality_start") or 0) + (int(state.get("quality_count") or 0) // max(1, int(state.get("quality_shift") or 1))),
                    quality_final=int(state.get("quality_final", 3)),
                    quality_stage_override=(
                        quality_stage if multiple_quality else (
                            int(state.get("quality_start") or 0)
                            if not int(state.get("quality_shift") or 0)
                            and state.get("caption") is not None and _quality_pattern().search(state.get("caption") or "")
                            else None
                        )
                    ),
                )
                total_copied += int(outcome.get("copied") or 0)
                total_missing += int(outcome.get("missing") or 0)
                total_ignored += int(outcome.get("ignored") or 0)
                total_errors.extend(outcome.get("errors") or [])
            expected_deliveries = len(destinations)
            if total_copied > 0:
                if multiple_quality:
                    next_position = multiple_position + 1
                    if next_position >= multiple_stages:
                        state["count"] = int(state.get("count") or 0) + 1
                        state["multiple_quality_position"] = 0
                    else:
                        state["multiple_quality_position"] = next_position
                else:
                    state["count"] = int(state.get("count") or 0) + 1
                if state.get("quality_shift"):
                    state["quality_count"] = int(state.get("quality_count") or 0) + 1
                if total_copied == expected_deliveries:
                    state["source_message_ids"].append(mid)
            _cleanup(tg, uid, state, mid if total_copied == expected_deliveries else None, keep_progress=True)
            status = "processed" if total_copied == expected_deliveries else "partially processed" if total_copied else "ignored (not editable)" if total_ignored else "failed/skipped"
            detail = "Message {}: {} ({} / {} destinations).\nDeleted/unavailable ignored: {}\nNon-editable ignored: {}\n{}".format(
                mid, status, total_copied, expected_deliveries, total_missing, total_ignored, _quality_progress(state)
            )
            if total_errors:
                detail += " Errors: " + " | ".join(total_errors[:2])
            _progress_prompt(tg, uid, state, detail + "\nSend the next post. It will process automatically in sequence.")
            return True

        if state.get("step") in {"source_first", "source_last"}:
            source_chat, source_mid = _forwarded_source_message(msg, tg)
            if not source_chat or not source_mid:
                _prompt(tg, uid, state, "⚠️ Send a forwarded source message or paste its t.me message link. Hidden-source forwards cannot identify a range.")
                _delete(tg, cid, mid)
                return True
            if state["step"] == "source_first":
                allowed, reason = _bot_admin_check(tg, source_chat)
                if not allowed:
                    _prompt(tg, uid, state, "Source permission failed: " + reason + " Bot must be an admin in the source chat. Fix permissions and forward the first message again.")
                    _delete(tg, cid, mid)
                    return True
                state["source_chat_id"] = source_chat
                state["source_first_id"] = source_mid
                state["step"] = "source_last"
                _cleanup(tg, uid, state, mid)
                _progress_prompt(tg, uid, state, "<i>FIRST forward saved. Now forward the LAST message or paste its Telegram link from the SAME source chat.</i>")
                return True
            if source_chat != int(state.get("source_chat_id") or 0):
                _prompt(tg, uid, state, "⚠️ Both messages must belong to the same source chat. Send the correct LAST message or its Telegram link again.")
                _delete(tg, cid, mid)
                return True
            first_id = int(state.get("source_first_id") or 0)
            if source_mid < first_id:
                _prompt(tg, uid, state, "⚠️ The LAST message is earlier than the FIRST message. Send the correct last message or its Telegram link.")
                _delete(tg, cid, mid)
                return True
            state["source_last_id"] = source_mid
            if state.get("queue_mode") and uid not in _TASK_QUEUE_RUNNING:
                queue_count = _queue_count(uid)
                if queue_count is None:
                    _progress_prompt(tg, uid, state, "Task was not saved because queue storage is unavailable. Nothing was queued; check MongoDB and retry the LAST forward.")
                    return True
                if queue_count >= 100:
                    _progress_prompt(tg, uid, state, "Maximum 100 tasks reached. Tap Start to process the saved queue.")
                    _delete(tg, cid, mid)
                    return True
                task = dict(state)
                task["source_chat_id"] = int(source_chat)
                task["source_first_id"] = int(first_id)
                task["source_last_id"] = int(source_mid)
                task["step"] = "source_last"
                task["queue_mode"] = False
                task["change_task_id"] = str(task.get("change_task_id") or secrets.token_hex(12))
                state["change_task_id"] = task["change_task_id"]
                task["change_delivery_cursors"] = {}
                task["bot_messages"] = []
                task.pop("progress_message_id", None)
                task.pop("destination_prompt_message_id", None)
                report_mid = int(state.get("progress_message_id") or 0)
                if not report_mid:
                    _progress_prompt(tg, uid, state, "Task was not saved because its persistent process panel is missing. Restart /change and retry.")
                    return True
                task["change_report_message_id"] = report_mid
                if not _queue_append(uid, task):
                    _progress_prompt(tg, uid, state, "Task was not saved because MongoDB is unavailable. Nothing was queued; check the database and retry the LAST forward.")
                    return True
                _cleanup(tg, uid, state, mid)
                control_state = {
                    "step": "queue_confirm", "saved_report": True, "progress_message_id": report_mid,
                    "count": 0,
                    "bot_messages": [],
                    "destination_ids": list(_FIXED_DESTINATIONS),
                    "destination_id": _FIXED_DESTINATIONS[0],
                    "queue_mode": True,
                }
                _STATES[uid] = control_state
                markup = {"inline_keyboard": [[
                    {"text": "Start", "callback_data": "change:queue:start"},
                ]]}
                _prompt(tg, uid, control_state, "✨ Task {} saved in sequence. Send another caption to add the next task, or tap Start to run the saved queue in order.".format(queue_count + 1), markup)
                return True
            token = os.getenv("BOT_TOKEN", "").strip()
            if not token:
                _prompt(tg, uid, state, "⚠️ BOT_TOKEN is missing; the message range cannot be copied. Your source message is kept; resend the LAST message after fixing the bot token.")
                return True
            _cleanup(tg, uid, state, mid)
            if state.get("multiple_quality"):
                try:
                    eligible_sources, missing_sources, ignored_sources, scan_errors = _collect_change_range_sources(
                        tg, source_chat, first_id, source_mid, uid,
                        cover_required=bool(state.get("cover_id")),
                    )
                    if scan_errors and state.get("change_task_id"):
                        raise _ChangeQueueCheckpointFailed("Could not verify the source order. Retry the range scan.")
                    state["preflight_missing"] = missing_sources
                    state["preflight_ignored"] = ignored_sources
                    report = _copy_multiple_quality_rounds(
                        tg, uid, state, source_chat, first_id, source_mid,
                        list(dict.fromkeys(state.get("destination_ids") or [state["destination_id"]])), token,
                        source_messages=eligible_sources,
                    )
                    if scan_errors:
                        report += "\nRange scan stopped: " + " | ".join(scan_errors[:2])
                    _complete_change_task_report(tg, uid, state, report)
                except _ChangeQueueCheckpointFailed as exc:
                    state["change_task_failed"] = True
                    tg("sendMessage", {"chat_id": uid, "text": str(exc)})
                except Exception as exc:
                    state["change_task_failed"] = True
                    _progress_prompt(tg, uid, state, "Multiple Quality range failed: " + str(exc)[:250])
                finally:
                    _STATES.pop(uid, None)
                return True
            _progress_prompt(tg, uid, state, "<i>Processing...</i>\nDeleted or non-forwardable source messages are skipped; the run stops only on other delivery/processing failures.\n" + _quality_progress(state))
            try:
                destinations = list(dict.fromkeys(state.get("destination_ids") or [state["destination_id"]]))
                outcomes = []
                total_ids = source_mid - first_id + 1
                destination_names = {str(item.get("id")): str(item.get("title") or "Destination") for item in state.get("destination_names") or []}
                progress_lock = threading.Lock()
                destination_progress = {
                    int(destination): {
                        "done": int(
                            (state.get("change_delivery_cursors") or {})
                            .get(str(int(destination)), {})
                            .get("copied") or 0
                        ),
                        "skipped": 0,
                    }
                    for destination in destinations
                }

                def _make_range_progress(destination):
                    target_title = destination_names.get(str(destination), "Destination")

                    def _range_progress(done, skipped, source_message_id):
                        _check_process_cancelled()
                        with progress_lock:
                            destination_progress[int(destination)] = {
                                "done": int(done), "skipped": int(skipped)
                            }
                            completed = sum(item["done"] for item in destination_progress.values())
                            total = total_ids * len(destinations)
                            detail = " | ".join(
                                "{} {}/{}".format(
                                    destination_names.get(str(dest), "Destination"),
                                    destination_progress[int(dest)]["done"],
                                    total_ids,
                                )
                                for dest in destinations
                            )
                            progress_text = "Parallel delivery: {}/{} messages\n{}".format(completed, total, detail)
                            shift = int(state.get("quality_shift") or 0)
                            if shift:
                                labels = ("480p", "720p", "1080p", "4K")
                                start_stage = int(state.get("quality_start") or 0)
                                final_stage = int(state.get("quality_final", 3))
                                stage = min(final_stage, start_stage + max(0, done - 1) // shift)
                                current = done - (stage - start_stage) * shift
                                current_label = "{}/{}".format(current, shift) if stage < final_stage else "{} (final quality)".format(current)
                                progress_text += "\nQuality Shift: {}\n{}: {}\nCurrent Quality Count: {}".format(
                                    _quality_sequence_label(start_stage, final_stage),
                                    target_title,
                                    labels[stage],
                                    current_label,
                                )
                            _progress_prompt(tg, uid, state, progress_text)

                    return _range_progress

                range_args = {
                    "source_chat": source_chat,
                    "first_id": first_id,
                    "last_id": source_mid,
                    "caption": state.get("caption"),
                    "entities": state.get("entities") or [],
                    "count_start": int(state.get("count") or 0),
                    "token": token,
                    "cover_id": state.get("cover_id"),
                    "metadata_chat_id": uid,
                    "quality_shift": int(state.get("quality_shift") or 0),
                    "quality_start": (
                        int(state.get("quality_start") or 0)
                        + int(state.get("quality_count") or 0) // max(1, int(state.get("quality_shift") or 1))
                    ),
                    "quality_final": int(state.get("quality_final", 3)),
                    "quality_stage_override": (
                        int(state.get("quality_start") or 0)
                        if not state.get("multiple_quality") and not int(state.get("quality_shift") or 0)
                        and state.get("caption") is not None and _quality_pattern().search(state.get("caption") or "")
                        else None
                    ),
                    "start_ordinal": 1,
                }

                # Each destination gets its own ordered worker: source IDs are
                # processed ascending within that destination, while destinations
                # run concurrently for speed. Worker completion cannot reorder
                # messages inside a destination.
                results_by_destination = {}
                def _run_destination_range(destination):
                    with telegram_limits.operation(check=getattr(tg, "check_worker", None)):
                        return _deliver_range(destination)

                def _deliver_range(destination):
                    _check_process_cancelled()
                    cursor = (
                        state.get("change_delivery_cursors") or {}
                    ).get(str(int(destination)), {})
                    return _copy_change_range(
                        tg, range_args["source_chat"], range_args["first_id"],
                        range_args["last_id"], int(destination),
                        range_args["caption"], range_args["entities"],
                        range_args["count_start"], token=range_args["token"],
                        cover_id=range_args["cover_id"],
                        metadata_chat_id=range_args["metadata_chat_id"],
                        quality_shift=range_args["quality_shift"],
                        quality_start=range_args["quality_start"],
                        quality_final=range_args["quality_final"],
                        start_ordinal=range_args["start_ordinal"],
                        resume_after_id=int(cursor.get("message_id") or first_id - 1),
                        completed_before=int(cursor.get("copied") or 0),
                        pin_state=state,
                        progress_callback=_make_range_progress(int(destination)),
                    )
                with ThreadPoolExecutor(max_workers=min(8, len(destinations))) as executor:
                    futures = {executor.submit(_run_destination_range, dest): int(dest) for dest in destinations}
                    for future in as_completed(futures):
                        results_by_destination[futures[future]] = future.result()
                outcomes = [(destination, results_by_destination[destination]) for destination in destinations]
                summary = "✅ Range complete.\nSource ID range: {}–{} ({} IDs checked)".format(first_id, source_mid, total_ids)
                names = {str(item.get("id")): str(item.get("title") or "Destination") for item in state.get("destination_names") or []}
                for destination, outcome in outcomes:
                    summary += "\nDestination {}: delivered {}, skipped {}, deleted/unavailable ignored {}, errors {}".format(
                        names.get(str(destination), "Destination"), outcome["copied"], outcome["skipped"], outcome.get("missing", 0), len(outcome["errors"])
                    )
                    available_ids = max(0, total_ids - int(outcome.get("missing", 0)))
                    summary += "\nTotal processed: {} / {} available messages".format(outcome["copied"], available_ids)
                    shift = int(state.get("quality_shift") or 0)
                    if shift:
                        labels = ("480p", "720p", "1080p", "4K")
                        first_stage = int(state.get("quality_start") or 0)
                        last_stage = int(state.get("quality_final", 3))
                        summary += "\nQuality Shift: " + _quality_sequence_label(first_stage, last_stage)
                        stages = []
                        for stage in range(first_stage, last_stage + 1):
                            _check_process_cancelled()
                            done = max(0, outcome["copied"] - (stage - first_stage) * shift)
                            if stage < last_stage:
                                done = min(shift, done)
                                stages.append("{}: {}/{}".format(labels[stage], done, shift))
                            else:
                                stages.append("{}: {} (final quality)".format(labels[stage], done))
                        summary += "\nCurrent Quality Progress: " + " | ".join(stages)
                    if outcome["errors"]:
                        summary += "\nErrors: " + " | ".join(outcome["errors"][:2])
                _complete_change_task_report(tg, uid, state, summary)
            except _ChangeQueueCheckpointFailed as exc:
                state["change_task_failed"] = True
                tg("sendMessage", {"chat_id": uid, "text": str(exc)})
            except Exception as exc:
                state["change_task_failed"] = True
                _prompt(tg, uid, state, "⚠️ Error while processing the range: " + str(exc)[:250])
            finally:
                _STATES.pop(uid, None)
            return True

        if state["step"] == "file":
            fid, kind, name, mime = _media(msg)
            if not fid:
                _prompt(tg, uid, state, "Send a video or document/file.")
                _delete(tg, cid, mid)
                return True
            job = dict(state)
            next_count = (
                (int(state.get("quality_count") or 0) % max(1, int(job.get("quality_shift") or 1))) + 1
                if job.get("quality_shift")
                else int(state.get("count") or 0) + 1
            )
            caption = job.get("caption")
            entities = job.get("entities") or []
            if caption is None:
                # "none" means keep the source file's original caption unchanged.
                caption = msg.get("caption")
                entities = msg.get("caption_entities") or []
            else:
                if job.get("quality_shift"):
                    quality_position = int(job.get("quality_count") or 0)
                    stage = min(int(job.get("quality_final", 3)), int(job.get("quality_start") or 0) + quality_position // int(job["quality_shift"]))
                    # next_count is the position inside the current quality batch,
                    # so every count format restarts when the quality stage changes.
                    caption, entities = _replace_quality(caption, entities, stage)
                elif not job.get("multiple_quality") and _quality_pattern().search(caption):
                    caption, entities = _replace_quality(caption, entities, int(job.get("quality_start") or 0))
                caption, entities = _replace_count(caption, entities, next_count)
            is_video_file = kind == "video" or (kind == "document" and (
                str(mime or "").lower().startswith("video/")
                or str(name or "").lower().endswith((".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".mpeg", ".mpg", ".3gp"))
            ))
            if job.get("delivery_mode") == "video" and not is_video_file:
                _prompt(tg, uid, state, "⚠️ Video mode needs a video file (video message or a video document such as MP4). Choose Normal for other file types.")
                _delete(tg, cid, mid)
                return True
            if job.get("cover_id") and not is_video_file and job.get("delivery_mode") == "video":
                _prompt(tg, uid, state, "⚠️ A custom cover can only be applied to a video. Send a video file in Video mode, or restart and choose Normal.")
                
                _delete(tg, cid, mid)
                return True
            _STATES[uid]["step"] = "file"
        token = os.getenv("BOT_TOKEN", "").strip()
        try:
            if not token:
                raise RuntimeError("BOT_TOKEN is missing")
            payload = {"chat_id": int(job.get("destination_id") or uid)}
            # Preserve the source message's inline keyboard verbatim, including
            # Telegram button styles/colors and callback/URL data.
            source_markup = msg.get("reply_markup")
            if isinstance(source_markup, dict) and source_markup.get("inline_keyboard"):
                payload["reply_markup"] = json.dumps(source_markup, ensure_ascii=False)
            if caption is not None:
                payload["caption"] = caption
                payload["caption_entities"] = json.dumps(entities, ensure_ascii=False)
            if kind == "video" or (job.get("delivery_mode") == "video" and is_video_file):
                payload["video"] = fid
                # Reusing a document file_id as a video is not accepted by every
                # Telegram file path. If Telegram rejects it, download that source
                # temporarily and upload it as a video. No permanent file storage.
                if job.get("cover_id") and job.get("cover_is_photo"):
                    payload["cover"] = job["cover_id"]
                if job.get("cover_id") and not job.get("cover_is_photo"):
                    with tempfile.TemporaryDirectory(prefix="change-video-") as td:
                        cover_raw = os.path.join(td, "cover-input")
                        cover_jpg = os.path.join(td, "cover.jpg")
                        _download_cover(token, job["cover_id"], cover_raw)
                        with Image.open(cover_raw) as im:
                            im.seek(0)
                            im.convert("RGB").save(cover_jpg, "JPEG", quality=95, subsampling=0, optimize=True)
                        with open(cover_jpg, "rb") as cover_file:
                            response = _telegram_http_post(
                                API.format(token) + "/sendVideo",
                                data=payload,
                                files={"cover": ("cover.jpg", cover_file, "image/jpeg")},
                                timeout=180,
                            )
                        result = response.json()
                        if not result.get("ok") and kind == "document":
                            _download_cover(token, fid, os.path.join(td, "source-video"))
                            source_path = os.path.join(td, "source-video")
                            with open(source_path, "rb") as source_file, open(cover_jpg, "rb") as cover_file:
                                result = _telegram_http_post(API.format(token) + "/sendVideo",
                                    data={k:v for k,v in payload.items() if k != "video"},
                                    files={"video": (name or "video.mp4", source_file, mime or "video/mp4"),
                                           "cover": ("cover.jpg", cover_file, "image/jpeg")}, timeout=300).json()
                else:
                    result = _telegram_http_post(API.format(token) + "/sendVideo", data=payload, timeout=180).json()
                    if not result.get("ok") and kind == "document":
                        with tempfile.TemporaryDirectory(prefix="change-video-") as td:
                            safe_name = os.path.basename(str(name or "source-video")).replace("/", "_").replace("\\", "_")
                            if safe_name in {"", ".", ".."}:
                                safe_name = "source-video"
                            source_path = os.path.join(td, safe_name)
                            _download_cover(token, fid, source_path)
                            with open(source_path, "rb") as source_file:
                                result = _telegram_http_post(API.format(token) + "/sendVideo",
                                    data={k:v for k,v in payload.items() if k != "video"},
                                    files={"video": (name or "video.mp4", source_file, mime or "video/mp4")},
                                    timeout=300).json()
            elif kind == "photo":
                payload["photo"] = fid
                result = _telegram_http_post(API.format(token) + "/sendPhoto", data=payload, timeout=180).json()
            elif kind == "audio":
                payload["audio"] = fid
                result = _telegram_http_post(API.format(token) + "/sendAudio", data=payload, timeout=180).json()
            elif kind == "animation":
                payload["animation"] = fid
                result = _telegram_http_post(API.format(token) + "/sendAnimation", data=payload, timeout=180).json()
            elif kind == "voice":
                payload["voice"] = fid
                result = _telegram_http_post(API.format(token) + "/sendVoice", data=payload, timeout=180).json()
            elif job.get("cover_id"):
                with tempfile.TemporaryDirectory(prefix="change-") as td:
                    raw = os.path.join(td, "cover-input")
                    jpg = os.path.join(td, "cover.jpg")
                    _download_cover(token, job["cover_id"], raw)
                    with Image.open(raw) as im:
                        im.thumbnail((320, 320), Image.Resampling.LANCZOS)
                        im.convert("RGB").save(jpg, "JPEG", quality=90, optimize=True)
                    with open(jpg, "rb") as thumb:
                        result = _telegram_http_post(API.format(token) + "/sendDocument", data={**payload, "document": fid},
                            files={"thumbnail": ("cover.jpg", thumb, "image/jpeg")}, timeout=180).json()
            else:
                payload["document"] = fid
                result = _telegram_http_post(API.format(token) + "/sendDocument", data=payload, timeout=180).json()
            if not result.get("ok"):
                raise RuntimeError(result.get("description", "Telegram could not return the updated file"))
            delivery_pin.first(tg, state, payload["chat_id"], (result.get("result") or {}).get("message_id"))
            with _LOCK:
                state = _STATES.get(uid)
                if state:
                    state["count"] = int(state.get("count") or 0) + 1 if state.get("quality_shift") else next_count
                    if state.get("quality_shift"):
                        state["quality_count"] = int(state.get("quality_count") or 0) + 1
                    _cleanup(tg, uid, state, mid, keep_progress=True)
                    _progress_prompt(
                        tg, uid, state,
                        "File processed.\n" + _quality_progress(state) + "\nSend the next file or /cancel to stop.",
                    )

            return True
        except Exception as exc:
            with _LOCK:
                state = _STATES.get(uid)
                if state:
                    _prompt(tg, uid, state, "Could not update file: " + str(exc)[:300])
                    _delete(tg, cid, mid)
            return True
    return False


def handle_callback(cq, tg, is_admin, admin_ids):
    """Handle inline choices while preserving the active change panel message."""
    data = str(cq.get("data") or "")
    if not data.startswith("change:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    chat = message.get("chat") or {}
    if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
        return True
    with _LOCK:
        state = _STATES.get(uid)
        callback_mid = int(message.get("message_id") or 0)
        if not state or callback_mid != int(state.get("progress_message_id") or 0):
            return True
        if data == "change:queue:continue" and state.get("queue_recovery_pending"):
            if state.get("queue_recovery_blocked"):
                return True
            if state.get("change_recovery_separate_panel"):
                _delete(tg, uid, callback_mid)
            elif state.get("change_report_completed"):
                tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": callback_mid,
                                              "reply_markup": {"inline_keyboard": []}})
            _STATES.pop(uid, None)
            _TASK_QUEUE_RUNNING.add(uid)
            threading.Thread(
                target=_run_change_task_queue,
                args=(uid, tg, is_admin, admin_ids),
                daemon=True,
                name=f"changeT-recovery-{uid}",
            ).start()
            return True
        if data == "change:queue:clear" and state.get("queue_recovery_pending"):
            if not _queue_clear(uid):
                _progress_prompt(
                    tg, uid, state,
                    "MongoDB could not clear the /change queue. Saved tasks were left unchanged; check the database and retry.",
                    {"inline_keyboard": []},
                )
                return True
            if state.get("change_report_completed"):
                tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": callback_mid,
                                              "reply_markup": {"inline_keyboard": []}})
            else:
                _progress_prompt(tg, uid, state, "✨ The saved /change queue was cleared by the owner.",
                                 {"inline_keyboard": []})
            _STATES.pop(uid, None)
            return True
        if state.get("queue_recovery_pending"):
            return True
        allowed = {
            "quality_mode": {
                "change:quality-mode:batch": "Batch",
                "change:quality-mode:multiple": "Multiple",
            },
            "mode": {
                "change:mode:one-by-one": "One by One",
                "change:mode:range": "Range",
            },
            "batch_start": {
                "change:quality-default": "Default",
                **{"change:batch-start:" + label: label for label in ("480p", "720p", "1080p", "4k")},
            },
            "quality_start": {
                "change:quality-default": "Default",
                **{"change:quality-start:" + label: label for label in ("480p", "720p", "1080p", "4k")},
            },
            "batch_final": {
                "change:batch-final:" + label: label for label in ("480p", "720p", "1080p", "4k")
            },
            "quality_final": {
                "change:quality-final:" + label: label for label in ("480p", "720p", "1080p", "4k")
            },
            "queue_confirm": {
                "change:queue:start": "Start",
            },
        }
        choice = allowed.get(state.get("step"), {}).get(data)
        if choice is None:
            return True
    synthetic = {
        "message_id": 0,
        "from": {"id": uid},
        "chat": {"id": int(chat.get("id") or uid), "type": "private"},
        "text": choice,
    }
    return handle_message(synthetic, tg, is_admin, admin_ids)
