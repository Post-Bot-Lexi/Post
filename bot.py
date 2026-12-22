# ---------------------------------------------------------------------------
# Strict Rule-
# "agar Future me koi koi new feature add hoga ya old features update hoge unka
# name change hoga ya kuch bhi toh uske le new Premium Emojis use karna jo bhi
# Features Button add krega usme Or vo Premium Emoji Uss button/text/feature ke
# hisab se 100% Logically Match hona chahiye or 100% Working honi chahiye kahi
# bhi Codes leak hokar visible nahi hone chahiye.
# Har Text/Button/Feature se related Premium Emoji pehle find karo, phir usme se
# sabse best aur 100% logically matching Premium Emoji select karo.
# Hamesha sirf Premium Emojis hi use honge; UI me kahin bhi Normal Emojis use nahi
# kiye jayenge."
# ---------------------------------------------------------------------------
import os
import sys
from ui import formatting as ui_format, preview as preview_ui
from features import replace_media, widget
import re
import html as html_lib
import base64
import copy
import json
import time
import uuid
import hmac
import hashlib
import threading
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor, Future


class BoundedThreadPoolExecutor(ThreadPoolExecutor):
    """Bound in-memory work on small Render instances during update bursts."""
    def __init__(self, max_workers=None, *, max_queue=16, **kwargs):
        workers = max(1, int(max_workers or 1))
        self._queue_slots = threading.BoundedSemaphore(workers + max(1, int(max_queue)))
        super().__init__(max_workers=workers, **kwargs)
    def submit(self, fn, /, *args, **kwargs):
        if not self._queue_slots.acquire(blocking=False):
            fut = Future()
            fut.set_exception(RuntimeError("executor queue is full"))
            return fut
        try:
            fut = super().submit(fn, *args, **kwargs)
        except BaseException:
            self._queue_slots.release()
            raise
        fut.add_done_callback(lambda _f: self._queue_slots.release())
        return fut
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import requests
from requests.adapters import HTTPAdapter
from flask import Flask, request, jsonify, send_file, Response, stream_with_context
from core import scheduled_task_queue as _scheduled_task_queue, telegram_limits
from features import alarm_clock as _alarm_clock

try:
    from core.mongo_storage import MongoStorage
except Exception as _mongo_import_error:
    MongoStorage = None
    print(f"MONGODB DRIVER IMPORT ERROR: {_mongo_import_error}", flush=True)

app = Flask(__name__)

# ---------------------------------------------------------------------------
# B2 configuration
# PREMIUM UI RULE — PERMANENT:
# Any future change must keep the complete UI on working Telegram Premium Emojis;
# never add normal UI emojis. Any new option, feature, button, pack or text must
# use a logical Premium Emoji and the established Main-Heading/Small-Caps font rules.
# Existing behavior must remain working; UI-only configuration should stay code-side
# wherever practical to minimize unnecessary Render/Supabase load.
# ---------------------------------------------------------------------------
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
# This repository runs one Post bot against the PostBot MongoDB database.
# Log only Telegram's public numeric bot ID; never expose BOT_TOKEN itself.
BOT_ID = str(BOT_TOKEN.split(":", 1)[0]) if BOT_TOKEN and ":" in BOT_TOKEN else ""
print(f"BOT CONFIG: bot_id={BOT_ID or 'missing'}", flush=True)

WEBHOOK_SECRET_TOKEN = os.environ.get("WEBHOOK_SECRET_TOKEN", "").strip()
REQUIRE_WEBHOOK_SECRET = os.environ.get("REQUIRE_WEBHOOK_SECRET", "true").lower() in {"1", "true", "yes", "on"}
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or (("https://" + os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()) if os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip() else "")).strip().rstrip("/")

DEFAULT_NON_USER_MESSAGE = '<tg-emoji emoji-id="5929331428780151040">⛔</tg-emoji> Aᴄᴄᴇss Nᴏᴛ Aᴠᴀɪʟᴀʙʟᴇ.\n\nPʟᴇᴀsᴇ Cᴏɴᴛᴀᴄᴛ Tʜᴇ Aᴅᴍɪɴɪsᴛʀᴀᴛᴏʀ.'


def _owner_ids():
    # Unlimited owner IDs: comma/semicolon/space lists and numbered Render vars.
    out = set()
    for key, raw in os.environ.items():
        if not re.fullmatch(r"OWNER_IDS?|OWNER_ID_\d+", key.upper()):
            continue
        for value in re.split(r"[,;\s]+", str(raw or "").strip()):
            if not value:
                continue
            try:
                owner_id = int(value)
                if owner_id > 0:
                    out.add(owner_id)
            except (TypeError, ValueError):
                print(f"OWNER IDS: ignoring invalid value in {key}", flush=True)
    return out

OWNER_IDS = _owner_ids()
print(f"OWNER IDS: loaded {len(OWNER_IDS)} configured owner(s)", flush=True)
# Internal compatibility alias: application features still use this set for
# permission checks, but it is populated exclusively from OWNER_ID.
ADMIN_IDS = OWNER_IDS
PAGE_PARENTS = {}
DIRECT_PAGES = {}


MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
MONGODB_DATABASE = os.environ.get("MONGODB_DATABASE", "").strip()
supabase = None  # Compatibility name retained for the existing feature code.
if MongoStorage and MONGODB_URI and MONGODB_DATABASE:
    try:
        supabase = MongoStorage(MONGODB_URI, MONGODB_DATABASE)
        supabase.client.admin.command("ping")
        try:
            telegram_limits.configure(supabase.raw_db["telegram_rate_limits"])
        except Exception as exc:
            print(f"TELEGRAM COOLDOWN RESTORE FAILED: {type(exc).__name__}", flush=True)
        print(f"MONGODB READY database={MONGODB_DATABASE}", flush=True)
    except Exception as exc:
        supabase = None
        print(f"MONGODB INIT ERROR: {exc}", flush=True)
elif not MONGODB_URI:
    print("MONGODB INIT ERROR: MONGODB_URI is not configured", flush=True)
elif not MONGODB_DATABASE:
    print("MONGODB INIT ERROR: MONGODB_DATABASE is not configured", flush=True)

# Keep connection and response stalls bounded. File-ID based delivery does
# not upload media bytes from this process, and a 90-second read timeout made
# ordinary UI actions appear frozen during Telegram/network stalls.
TG_TIMEOUT = (5.0, 20.0)
TG_LOCAL = threading.local()

# Only idempotent read/edit operations may be retried after connection errors.
# Telegram does not offer idempotency keys for creating/copying messages, so an
# ambiguous timeout must not trigger a duplicate prompt or published post.
_TG_SAFE_RETRY_METHODS = {
    "editMessageText", "editMessageCaption", "editMessageMedia",
    "editMessageReplyMarkup", "getFile", "getMe", "getChat",
    "getChatMember", "getChatAdministrators", "getWebhookInfo",
    "setWebhook", "deleteWebhook",
}

def _tg_session():
    session = getattr(TG_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        # Keep Telegram connections warm and allow concurrent UI/API calls
        # without creating a new TCP connection for every panel action.
        session.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0))
        session.headers.update({"Connection": "keep-alive"})
        TG_LOCAL.session = session
    return session

# ---------------------------------------------------------------------------
# Transient runtime state. Navigation/session state is intentionally NOT stored
# in the database. Drafts themselves are persistent in MongoDB Atlas.
# ---------------------------------------------------------------------------
STATE_LOCK = threading.RLock()
SESSIONS = {}
ACTIVE_PANELS = {}
ACTIVE_CHAT_PANELS = {}
TITLE_EMOJI_PANELS = {}
TITLE_EMOJI_PANELS_LOCK = threading.RLock()
BUILDER_PREVIEWS = {}
BUILDER_PREVIEWS_LOCK = threading.RLock()
# Bot prompts/results in admin private chats are transient: remove them on the
# next user input or navigation, while preserving the active panel and preview.
PRIVATE_TRANSIENT_MESSAGES = {}
PRIVATE_TRANSIENT_MESSAGES_LOCK = threading.RLock()
ADMIN_INPUT_DELETE_PENDING = set()
ADMIN_INPUT_DELETE_LOCK = threading.RLock()
SESSION_TTL = 3600

# Short-lived runtime caches keep the critical Telegram UI path fast.
# They are performance caches only; MongoDB Atlas remains the source of truth.
CACHE_TTL = 15.0
ACCESS_CACHE_TTL = 60.0
TOUCH_INTERVAL = 60.0
SETTINGS_CACHE = {}
ACCESS_CACHE = {}
TOUCH_CACHE = {}
CACHE_LOCK = threading.RLock()
ACK_BACKGROUND = BoundedThreadPoolExecutor(max_workers=2, thread_name_prefix="b2-ack", max_queue=4)
CLEANUP_BACKGROUND = BoundedThreadPoolExecutor(max_workers=3, thread_name_prefix="b2-cleanup", max_queue=24)
ADMIN_DELETE_BACKGROUND = BoundedThreadPoolExecutor(max_workers=2, thread_name_prefix="b2-delete", max_queue=24)
CALLBACK_BACKGROUND = BoundedThreadPoolExecutor(max_workers=6, thread_name_prefix="b2-callback", max_queue=12)
# Update processing has its own pool so audit/profile DB work can never starve
# Telegram commands/messages. Per-user ordering is still enforced below.
# Telegram updates must stay in arrival order. A multi-worker pool can acquire
# per-user locks out of order and attach consecutive URLs to the wrong buttons.
# This FIFO worker is shared by Post Builder and /anime link workflows.
UPDATE_BACKGROUND = BoundedThreadPoolExecutor(max_workers=1, thread_name_prefix="b2-update", max_queue=64)
UPDATE_USER_LOCKS = {}
UPDATE_USER_LOCKS_LOCK = threading.RLock()

# One active workflow generation per admin. A new slash command fences off
# every older queued/running update for that user.
PROCESS_GENERATIONS = {}
PROCESS_GENERATIONS_LOCK = threading.RLock()
PROCESS_CANCEL_FENCES_COLLECTION = "process_cancel_fences"

class _ProcessCancelled(BaseException):
    """Internal control-flow exception: stop a superseded user workflow immediately."""

def _process_generation(uid):
    with PROCESS_GENERATIONS_LOCK:
        return int(PROCESS_GENERATIONS.get(str(int(uid or 0)), 0))

def _process_cancel_fence(uid):
    if not supabase:
        return 0
    record = supabase.db[PROCESS_CANCEL_FENCES_COLLECTION].find_one({"uid": int(uid or 0)})
    return int((record or {}).get("cancel_message_id") or 0)

def _prepare_queued_update(update):
    update = dict(update or {})
    is_callback = bool(update.get("callback_query"))
    payload = update.get("message") or update.get("callback_query") or update.get("channel_post") or update.get("edited_channel_post") or {}
    uid = int((payload.get("from") or {}).get("id") or 0)
    # Callback queries contain the bot's old panel message. Its message_id must
    # never be compared against the durable fence for incoming user messages.
    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    text_value = str(message.get("text") or "").strip() if not is_callback else ""
    is_private_admin = (
        str((message.get("chat") or {}).get("type") or "") == "private"
        and uid in ADMIN_IDS and is_admin(uid)
    )
    command_name = text_value.split(maxsplit=1)[0].split("@", 1)[0].lower() if text_value.startswith("/") else ""
    # /done is a harmless legacy input for automatic one-by-one workflows;
    # it must not invalidate an in-flight message processor.
    is_new_command = (is_private_admin and command_name in OWNER_COMMANDS | {"/copy_message"}
                      and command_name != "/done" and not _forwarded(message))
    is_channel_update = bool(update.get("channel_post") or update.get("edited_channel_post"))
    # Channel message IDs belong to their own chat and must not be compared
    # with the admin's private-chat cancel fence.
    message_id = int(message.get("message_id") or 0) if not is_callback and not is_channel_update else 0
    with PROCESS_GENERATIONS_LOCK:
        key = str(uid)
        if is_new_command:
            PROCESS_GENERATIONS[key] = int(PROCESS_GENERATIONS.get(key, 0)) + 1
            if supabase and message_id:
                supabase.db[PROCESS_CANCEL_FENCES_COLLECTION].update_one(
                    {"uid": uid}, {"$max": {"cancel_message_id": message_id}}, upsert=True
                )
            print(f"PROCESS PREEMPT: uid={uid} command={text_value.split()[0]} generation={PROCESS_GENERATIONS[key]} message_id={message_id}", flush=True)
        generation = int(PROCESS_GENERATIONS.get(key, 0))
    update["_process_generation"] = generation
    update["_process_cancel_fence"] = _process_cancel_fence(uid)
    update["_process_message_id"] = message_id
    return update

POLL_CONFLICT_BACKOFF = 8.0
DRAFT_CACHE = {}
EDIT_DRAFTS = {}
EDIT_DRAFTS_LOCK = threading.RLock()
EMOJI_LOOKUP_CACHE = {}
DRAFT_CACHE_TTL = 120.0
EMOJI_LOOKUP_CACHE_TTL = 120.0
DRAFT_LOCK = threading.RLock()

# Event-driven task runner: sleeps until the next due task, never polls on a timer.
SCHEDULED_TASK_WAKE = threading.Event()
SCHEDULED_TASK_WORKER_LOCK = threading.RLock()
SCHEDULED_TASK_WORKER_THREAD = None
SCHEDULED_TASK_WORKER_STOP = threading.Event()


def _update_user_lock(uid):
    key = str(int(uid or 0))
    with UPDATE_USER_LOCKS_LOCK:
        lock = UPDATE_USER_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            UPDATE_USER_LOCKS[key] = lock
        return lock


def _session(uid):
    now = time.time()
    with STATE_LOCK:
        s = SESSIONS.get(str(uid))
        if not isinstance(s, dict) or now - float(s.get("updated_at", now)) > SESSION_TTL:
            s = {}
        s["updated_at"] = now
        SESSIONS[str(uid)] = s
        return dict(s)


def _set_session(uid, data):
    data = dict(data or {})
    data["updated_at"] = time.time()
    with STATE_LOCK:
        SESSIONS[str(uid)] = data


def _clear_session(uid):
    with STATE_LOCK:
        SESSIONS.pop(str(uid), None)


def _confirm_panel(uid, chat_id, text, continue_text, continue_callback, cancel_callback, pending):
    state = _session(uid)
    state["confirm_pending"] = copy.deepcopy(pending or {})
    state["confirm_return"] = str(cancel_callback or "root")
    _set_session(uid, state)
    return panel_send(uid, chat_id, text, [
        [btn(str(continue_text), str(continue_callback), style="success")],
        [btn("Cancel", str(cancel_callback), style="danger")],
    ])


# ---------------------------------------------------------------------------
# Telegram API
# Group/channel writes are denied by default. Explicit exceptions are:
#   * authorized message deletion for cleanup
_CHAT_MUTATION_METHODS = {
    "sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendAudio", "sendRichMessage",
    "sendDocument", "sendVoice", "sendVideoNote", "sendMediaGroup",
    "sendLocation", "sendVenue", "sendContact", "sendPoll", "sendDice",
    "sendSticker", "sendGame", "copyMessage", "copyMessages",
    "forwardMessage", "forwardMessages", "editMessageText",
    "editMessageCaption", "editMessageMedia", "editMessageReplyMarkup",
    "deleteMessage", "deleteMessages", "pinChatMessage", "unpinChatMessage",
    "unpinAllChatMessages", "stopPoll", "setChatPhoto", "deleteChatPhoto",
    "setChatTitle", "setChatDescription", "setChatStickerSet", "deleteChatStickerSet",
}
# These are content-delivery operations used by the post builder to publish
# drafts to an explicitly configured Telegram destination. They must be allowed
# for negative channel/group chat IDs; blocking them makes every channel publish
# fail before Telegram is even called (seen in production logs).
_DESTINATION_DELIVERY_METHODS = {
    "sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendAudio", "sendRichMessage",
    "sendDocument", "sendVoice", "sendVideoNote", "sendSticker", "sendMediaGroup",
    "copyMessage", "copyMessages", "forwardMessage", "forwardMessages",
}

def _track_transient(cid, mid):
    if mid:
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            items = PRIVATE_TRANSIENT_MESSAGES.setdefault(cid, [])
            if mid not in items:
                items.append(mid)


def _content_tg(method, payload):
    """Post previews, converted text and source messages keep their exact formatting."""
    previous = getattr(TG_LOCAL, "content", False)
    TG_LOCAL.content = True
    try:
        return tg(method, payload)
    finally:
        TG_LOCAL.content = previous


TASK_FEATURES = {"change", "anime", "auto", "forward"}
PICKER_TEXT = "<i>Select Option Below.👇</i>"
PICKER_ANCHORS = {}


def _picker_markup(markup):
    return isinstance(markup, dict) and any(
        isinstance(b, dict) and ("request_chat" in b or "request_users" in b)
        for row in markup.get("keyboard", []) for b in row)


def _retire_after_reply(uid, reply_id, pending, panel):
    """Commit a prompt-first command only when Telegram has returned its real message ID."""
    TG_LOCAL.pending_command = None
    if pending.get("continuation"):
        _delete_command_panel_ids([(uid, m) for m in pending["deferred"] if m != reply_id], uid)
        return
    old_ids = _command_panel_ids_load(uid)
    old = _forget_panel(uid)
    if old:
        old_ids.append(old)
    if panel:
        _remember_panel(uid, uid, reply_id)
    PAGE_PARENTS.pop(uid, None)
    DIRECT_PAGES.pop(uid, None)
    if pending.get("dismiss_keyboard") and PICKER_ANCHORS.get(uid) != reply_id:
        _dismiss_native_reply_keyboard(uid)
    _builder_preview_clear(uid)
    old_ids.extend((uid, m) for m in pending["deferred"])
    failed = _delete_command_panel_ids([pair for pair in old_ids if pair != (uid, reply_id)], uid)
    _command_panel_ids_save(uid, failed + [(uid, reply_id)])
    _cleanup_private_transient_messages(uid, uid, keep_ids=[reply_id])


def _retire_picker(cid, except_id=0):
    old = PICKER_ANCHORS.get(cid)
    if old and old != except_id:
        PICKER_ANCHORS.pop(cid, None)
        tg("deleteMessage", {"chat_id": cid, "message_id": old})


def tg(method, payload=None):
    active_uid = getattr(TG_LOCAL, "process_uid", None)
    active_generation = getattr(TG_LOCAL, "process_generation", None)
    if active_uid is not None and active_generation is not None:
        if _process_generation(active_uid) != int(active_generation):
            raise _ProcessCancelled()
    payload = dict(payload or {})
    payload.pop("_bypass_active_panel_router", None)
    payload.pop("_new_task_report", None)
    success = payload.pop("_ui_success", None)
    cleanup_now = payload.pop("_cleanup_after_edit", False)
    try:
        cid = int(payload.get("chat_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    private = cid > 0 and (cid in ADMIN_IDS or cid == getattr(TG_LOCAL, "private_uid", None))
    ui = (private and method not in {"copyMessage", "copyMessages", "forwardMessage", "forwardMessages"}
          and not getattr(TG_LOCAL, "content", False) and not payload.get("ephemeral_message_parameters"))
    task = getattr(TG_LOCAL, "task_chat", None) == cid and ui
    feature = getattr(TG_LOCAL, "panel_prompt_mode", False) and not task
    pending = getattr(TG_LOCAL, "pending_command", None)
    fresh = bool(pending and pending["uid"] == cid and pending.get("prompt_first"))
    active = _active_panel_for_chat(cid) if private and not fresh else None
    panel_id = active[1] if active else 0
    mid = int(payload.get("message_id") or 0)
    if pending and pending["uid"] == cid and method == "sendMessage" and (
            payload.get("reply_markup") or {}).get("remove_keyboard") and payload.get("text") in {"", "\u2063", "Keyboard dismissed."}:
        pending["dismiss_keyboard"] = True
        return {"ok": True, "result": {}}
    if private and method in {"deleteMessage", "deleteMessages"}:
        ids = [mid] if method == "deleteMessage" else list(payload.get("message_ids") or [])
        if pending and pending["uid"] == cid:
            pending["deferred"].update(ids)
            return {"ok": True, "result": True}
        if panel_id and panel_id in ids:
            ids = [n for n in ids if n != panel_id]
            if not ids:
                return {"ok": True, "result": True}
            payload["message_ids"] = ids

    payload.pop("_ui_picker", None)
    picker = ui and method == "sendMessage" and _picker_markup(payload.get("reply_markup"))
    if picker:
        payload.update(text=PICKER_TEXT, parse_mode="HTML")
        payload.pop("entities", None)
    if task and method in {"editMessageText", "sendMessage", "editMessageReplyMarkup"}:
        controls = payload.get("reply_markup") or {}
        for kind in ("inline_keyboard", "keyboard"):
            if kind in controls:
                controls = copy.deepcopy(controls)
                rows = [[b for b in row if not ui_format.is_cancel(b)] for row in controls[kind]]
                controls[kind] = [row for row in rows if row]
                payload["reply_markup"] = controls
        # Telegram tasks must remain editable. ReplyKeyboardRemove belongs
        # exclusively on the temporary keyboard dismissal message.
        if (method == "sendMessage" and controls.get("remove_keyboard")
                and payload.get("text") not in ("", "⁣", "Keyboard dismissed.")):
            payload.pop("reply_markup", None)
            controls = {}
        if method == "editMessageText" and not controls.get("inline_keyboard"):
            payload["reply_markup"] = {"inline_keyboard": []}
        if method == "sendMessage" and (controls.get("inline_keyboard") == [] or controls.get("keyboard") == []):
            payload.pop("reply_markup", None)
        if method == "sendMessage" and getattr(TG_LOCAL, "menu_task_mid", None) and not picker:
            method = "editMessageText"
            mid = payload["message_id"] = TG_LOCAL.menu_task_mid
            TG_LOCAL.menu_task_mid = None
            if not controls.get("inline_keyboard"):
                payload["reply_markup"] = {"inline_keyboard": []}
    markup = payload.get("reply_markup")
    inline = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    is_page = bool(inline)
    if (ui and feature and method == "editMessageReplyMarkup" and mid == panel_id and not is_page):
        payload["reply_markup"] = kb([[btn("Back", PAGE_PARENTS.get(cid, "ui:exit"))]])
        markup = payload["reply_markup"]
        inline = markup["inline_keyboard"]
        is_page = True
    if ui and feature and method in {"sendMessage", "editMessageText"}:
        if is_page and panel_id:
            method = "editMessageText"
            payload["message_id"] = panel_id
            mid = panel_id
        elif not is_page and mid and mid == panel_id:
            # A status/validation result cannot consume an interactive panel.
            method = "sendMessage"
            payload.pop("message_id", None)
            mid = 0
    if ui and method in {"sendPhoto", "sendVideo", "sendAnimation", "sendAudio", "sendDocument",
                         "editMessageCaption", "sendVoice"} and payload.get("caption") and not payload.get("caption_entities"):
        mode = str(payload.get("parse_mode") or "").lower()
        if mode in {"", "html"}:
            payload.update(caption=ui_format.prompt(payload["caption"], html_mode=mode == "html"), parse_mode="HTML")
    if ui and method in {"sendMessage", "editMessageText"} and "text" in payload:
        mode = str(payload.get("parse_mode") or "").lower()
        if not payload.get("entities") and mode in {"", "html"}:
            value = payload["text"]
            if is_page:
                value = ui_format.panel(value, getattr(TG_LOCAL, "feature_title", None))
            else:
                value = ui_format.prompt(value, success=success, html_mode=mode == "html")
            payload.update(text=value, parse_mode="HTML")
    if isinstance(markup, dict):
        markup = copy.deepcopy(markup)
        if ui and is_page and feature and method in {"sendMessage", "editMessageText", "editMessageReplyMarkup"}:
            parent = PAGE_PARENTS.get(cid) or "ui:exit"
            direct = bool(getattr(TG_LOCAL, "opening_feature", False) and not PAGE_PARENTS.get(cid))
            markup["inline_keyboard"] = ui_format.with_back(inline, parent, direct)
        for kind in ("inline_keyboard", "keyboard"):
            for row in markup.get(kind) or []:
                for idx, item in enumerate(row):
                    if isinstance(item, str):
                        if ui or kind == "keyboard":
                            row[idx] = ui_format.button_label(item, _fontpost_small_caps_label)
                    elif isinstance(item, dict):
                        preserve = item.pop("_preserve_button_content", False)
                        preserve = item.pop("_user_button_text", False) or preserve
                        if (ui or kind == "keyboard") and not preserve and item.get("text"):
                            item["text"] = ui_format.button_label(item["text"], _fontpost_small_caps_label)
        payload["reply_markup"] = markup
    # Only a successful page transition retires the previous page's messages.
    switching = ui and not task and method == "editMessageText" and is_page and mid == panel_id
    if switching:
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            previous = set(PRIVATE_TRANSIENT_MESSAGES.get(cid, []))
    result = _telegram_request(method, payload)
    if switching and "message is not modified" in str(result.get("description", "")).lower():
        return {"ok": True, "result": {"message_id": mid}}
    if switching and result.get("ok"):
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            new_ids = set(PRIVATE_TRANSIENT_MESSAGES.get(cid, [])) - previous
        cleanup = _cleanup_private_transient_messages if cleanup_now else _schedule_private_transient_cleanup
        cleanup(cid, cid, keep_ids=[mid, *new_ids])
    if task and method.startswith("editMessage") and "message is not modified" in str(result.get("description", "")).lower():
        return {"ok": True, "result": {"message_id": mid}}
    if ui and method in {"sendMessage", "sendDocument", "editMessageText"} and result.get("ok"):
        sent = int((result.get("result") or {}).get("message_id") or mid or 0)
        if sent and fresh and (method.startswith("send") or pending.get("continuation")):
            _retire_after_reply(cid, sent, pending, is_page and not task)
        if sent and picker:
            _retire_picker(cid, sent)
            PICKER_ANCHORS[cid] = sent
        elif (markup or {}).get("remove_keyboard"):
            _retire_picker(cid)
        if method != "sendMessage":
            return result
        if sent and task and not picker and payload.get("text") != "\u2063":
            ids = _command_panel_ids_load(cid)
            if (cid, sent) not in ids:
                _command_panel_ids_save(cid, ids + [(cid, sent)])
        _track_transient(cid, sent)
        if sent and is_page and feature and not panel_id and not fresh:
            _remember_panel(cid, cid, sent)
            _command_panel_ids_save(cid, [(cid, sent)])
    return result


def _check_current_update():
    if not _current_process_is_valid():
        raise _ProcessCancelled()


def _telegram_request(method, payload):

    # The admin input deletion worker owns this exact message ID. Avoid blocking
    # feature handlers on a redundant synchronous delete of the same input.
    if method == "deleteMessage" and not getattr(TG_LOCAL, "admin_input_delete_worker", False):
        try:
            delete_key = (int(payload.get("chat_id") or 0), int(payload.get("message_id") or 0))
            with ADMIN_INPUT_DELETE_LOCK:
                if delete_key in ADMIN_INPUT_DELETE_PENDING:
                    return {"ok": True, "description": "Admin input deletion already queued"}
        except (TypeError, ValueError):
            pass
    if method in _CHAT_MUTATION_METHODS:
        target = payload.get("chat_id")
        if method.startswith("editMessage") and not target:
            return {"ok": False, "description": "Group/channel edits are disabled"}
        try:
            target_id = int(target) if target is not None else 0
        except (TypeError, ValueError):
            target_id = 0
        if target_id < 0:
            # Publishing content to the draft's selected destination is expected.
            # Keep destructive/configuration actions blocked, but do not block the
            # actual outbound message/media delivery methods.
            allowed = (
                method == "deleteMessage"
                or method in _DESTINATION_DELIVERY_METHODS
                or method in {"editMessageText", "editMessageCaption", "editMessageMedia", "editMessageReplyMarkup"}
                # Caption builder may pin its first delivered format, silently,
                # and only in the configured caption destination.
                or (
                    method == "pinChatMessage"
                    and target_id == _CAPTION_DESTINATION
                    and payload.get("disable_notification") is True
                )
            )
            if not allowed:
                print(f"CHAT LOCK: blocked {method} for chat_id={target_id}", flush=True)
                return {"ok": False, "description": "Group/channel mutation is not allowed for this operation"}
    if not BOT_TOKEN:
        return {"ok": False, "description": "BOT_TOKEN is missing"}
    owner_action_state = getattr(TG_LOCAL, "owner_action_state", None)
    owner_action = _owner_chat_action_for_method(method, payload)
    if owner_action and owner_action_state:
        _owner_processing_set_action(owner_action)
    # Retry only methods known to be idempotent. Telegram has no idempotency
    # key for send/copy/forward calls: after an ambiguous timeout, retrying can
    # create duplicate prompts/posts whose message IDs were never returned.
    attempts = 2 if method in _TG_SAFE_RETRY_METHODS else 1
    last_error = None
    for attempt in range(attempts):
        try:
            started = time.monotonic()
            if method in {"sendChatAction", "answerCallbackQuery"}:
                request_timeout = (1.0, 2.0)
            elif method in {"sendMessage", "editMessageText", "editMessageCaption", "editMessageReplyMarkup"}:
                request_timeout = (2.5, 8.0)
            elif method == "editMessageMedia":
                request_timeout = (3.0, 12.0)
            else:
                request_timeout = TG_TIMEOUT
            r = telegram_limits.post(_tg_session(),
                f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                json=payload,
                timeout=request_timeout, check=_check_current_update,
            )
            elapsed = time.monotonic() - started
            try:
                data = r.json()
            except Exception:
                data = {"ok": False, "description": r.text[:500]}
            if (method.startswith("get") and attempt + 1 < attempts
                    and isinstance(getattr(r, "status_code", None), int) and r.status_code >= 500):
                time.sleep(0.35 * (2 ** attempt))
                continue
            if not data.get("ok"):
                # Already absent IDs are expected during inclusive range cleanup.
                # Suppress noisy ERROR logs for these normal delete outcomes.
                description = str(data.get("description") or "").lower()
                already_absent_delete = method == "deleteMessage" and any(
                    token in description for token in ("message to delete not found", "message_id_invalid")
                )
                if not already_absent_delete:
                    try:
                        diagnostic_chat_id = int(payload.get("chat_id") or 0)
                    except (TypeError, ValueError):
                        diagnostic_chat_id = 0
                    chat_kind = "private" if diagnostic_chat_id > 0 else (
                        "group_or_channel" if diagnostic_chat_id < 0 else "unknown"
                    )
                    markup = payload.get("reply_markup")
                    markup_kind = (
                        "request_chat" if isinstance(markup, dict) and any(
                            isinstance(button, dict) and "request_chat" in button
                            for row in (markup.get("keyboard") or []) for button in (row or [])
                        ) else "request_users" if isinstance(markup, dict) and any(
                            isinstance(button, dict) and "request_users" in button
                            for row in (markup.get("keyboard") or []) for button in (row or [])
                        ) else "other" if markup else "none"
                    )
                    print(
                        f"TELEGRAM {method} ERROR elapsed={elapsed:.2f}s "
                        f"chat_id={diagnostic_chat_id} chat_kind={chat_kind} "
                        f"message_id={payload.get('message_id', 'n/a')} "
                        f"markup={markup_kind} error={data.get('description', 'unknown')}",
                        flush=True,
                    )
            elif elapsed >= 8:
                print(f"TELEGRAM {method} SLOW SUCCESS elapsed={elapsed:.2f}s", flush=True)
            if method in {"deleteMessage", "deleteMessages"}:
                try:
                    private_chat_id = int(payload.get("chat_id") or 0)
                    description = str(data.get("description") or "").lower()
                    already_gone = any(token in description for token in ("message to delete not found", "message_id_invalid"))
                    if private_chat_id in ADMIN_IDS and (data.get("ok") or (method == "deleteMessage" and already_gone)):
                        raw_ids = (
                            [payload.get("message_id")]
                            if method == "deleteMessage"
                            else list(payload.get("message_ids") or [])
                        )
                        deleted_ids = {int(value) for value in raw_ids if int(value or 0)}
                        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
                            current = PRIVATE_TRANSIENT_MESSAGES.get(private_chat_id, [])
                            remaining = [value for value in current if int(value or 0) not in deleted_ids]
                            if remaining:
                                PRIVATE_TRANSIENT_MESSAGES[private_chat_id] = remaining
                            else:
                                PRIVATE_TRANSIENT_MESSAGES.pop(private_chat_id, None)
                except Exception:
                    pass
            if owner_action and owner_action_state:
                _owner_processing_set_action("typing")
            return data
        except requests.RequestException as exc:
            last_error = exc
            print(
                f"TELEGRAM {method} NETWORK ERROR attempt={attempt + 1}/{attempts} "
                f"elapsed_or_timeout={type(exc).__name__}",
                flush=True,
            )
            if attempt + 1 < attempts:
                # A small backoff lets transient TCP resets/timeouts recover.
                time.sleep(0.35 * (attempt + 1))
    if owner_action and owner_action_state:
        _owner_processing_set_action("typing")
    return {"ok": False, "description": type(last_error).__name__ if last_error else "Telegram request failed"}


def answer(cq_id, text="", alert=False):
    if cq_id:
        tg("answerCallbackQuery", {"callback_query_id": cq_id, "text": text, "show_alert": alert})


def _fontpost_normalize_keyboard(rows):
    """Convert every UI button to Premium-only icon presentation."""
    out = []
    emoji_re = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
    for row in (rows or []):
        nr = []
        for item in (row or []):
            b = dict(item or {})
            suppress_icon = bool(b.pop("_suppress_premium_icon", False))
            # Keep this private marker through keyboard normalization; kb() consumes it.
            preserve_content = bool(b.get("_preserve_button_content", False))
            original = str(b.get("text") or "")
            if original:
                icon = str(b.get("icon_custom_emoji_id") or "")
                if suppress_icon:
                    icon = ""
                    b.pop("icon_custom_emoji_id", None)
                elif preserve_content:
                    # This is saved user-authored button content. Keep exactly
                    # what the user entered; only an explicitly stored Premium
                    # Emoji icon is allowed to be attached.
                    pass
                elif not icon:
                    icon = _button_semantic_emoji_id(original)
                # UI buttons use native Premium icons. User-authored Post Button
                # labels are explicitly exempt so their text/emoji is untouched.
                if not preserve_content and not suppress_icon:
                    b["text"] = emoji_re.sub("", original).strip()
                else:
                    b["text"] = original
                if icon and str(icon).isdigit():
                    b["icon_custom_emoji_id"] = icon
            nr.append(b)
        out.append(nr)
    return out


def kb(rows):
    # UI/navigation labels use Small Caps, but Post Builder button labels are
    # user-authored content and must preserve the exact font/case the user sent.
    # The private marker is consumed here and never sent to Telegram.
    normalized = []
    for row in (rows or []):
        out_row = []
        for item in (row or []):
            button = dict(item or {})
            preserve_content = bool(button.pop("_preserve_button_content", False))
            preserve_content = bool(button.pop("_user_button_text", False)) or preserve_content
            button.pop("_suppress_premium_icon", None)
            if button.get("text") is not None:
                if preserve_content:
                    # Keep a private marker until tg() strips it before the
                    # Telegram API call; this protects delivered/source labels.
                    button["_preserve_button_content"] = True
                else:
                    action_style = _action_style(button.get("text"))
                    if action_style:
                        button["style"] = action_style
                    button["text"] = ui_format.button_label(button.get("text"), _fontpost_small_caps_label)
            out_row.append(button)
        normalized.append(out_row)
    return {"inline_keyboard": normalized}


def _font_button_label(style_label, style_id):
    """Render a concise font label; Bold stays plain to avoid a misleading suffix."""
    if str(style_id) == "26":
        return "Bold"
    value = str(style_label or "").strip()
    if " — " in value:
        name = value.split(" — ", 1)[1].strip()
    elif " - " in value:
        name = value.split(" - ", 1)[1].strip()
    else:
        name = value
    return font_convert(name, str(style_id))

def _button_emoji_key(callback):
    if not callback:
        return ""
    # Only static/admin-panel callbacks are configurable. Dynamic post/user
    # callbacks are intentionally excluded so the setting stays small and safe.
    value = str(callback)
    if ":" in value:
        return ""
    return value


def _button_semantic_emoji_id(label):
    """Return the code-side Premium Emoji matching a UI action."""
    raw = str(label or "").strip()
    clean = re.sub(r"^\s*(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF]|[\uFE0F]|[\u200D])+\s*", "", raw)
    norm = re.sub(r"[^a-z0-9]+", " ", clean.lower()).strip()
    if raw == "✨":
        return "5472164874886846699"
    if raw == "🗑":
        return "5465665476971471368"
    exact = {
        "add user": "5226945370684140473",
        "add by telegram id": "5226945370684140473",
        "add button": "5226945370684140473",
        "new row": "5226945370684140473",
        "add pack": "5226945370684140473",
        "active users": "5427009714745517609",
        "blocked users": "5465665476971471368",
        "back": "5469735272017043817",
        "cancel": "5465665476971471368",
        "remove pack": "5465665476971471368",
        "remove premium emoji": "5465665476971471368",
        "permanently remove": "5465665476971471368",
        "yes permanently remove": "5920052658743283381",
        "remove media": "5465665476971471368",
        "delete draft": "5465665476971471368",
        "delete row": "5465665476971471368",
        "previous": "5469770542288478598",
        "next": "5357080225463149588",
        "activity": "5197269100878907942",
        "drafts": "5431721976769027887",
        "open user": "5870994129244131212",
        "try again": "5375338737028841420",
        "open emojis": "5897501460509234625",
        "change font": "6107391568757397054",
        "same font": "6107391568757397054",
        "buttons": "6181690847961027504",
        "button colour": "5431456208487716895",
        "channel/group": "5264733042710181045",
        "user": "5870994129244131212",
        "publish": "5445284980978621387",
        "preview": "5228686859663585439",
        "name": "5210683855702354045",
        "title": "5334882760735598374",
        "post title": "5334882760735598374",
        "font": "6124975405385391463",
        "post": "5877700484453634587",
        "emojis": "5897501460509234625",
        "users": "5886412370347036129",
        "non-user message": "5929331428780151040",
        "move row up": "5469770542288478598",
        "move row down": "5357080225463149588",
        "new post": "5271769436091595473",
        "font": "6124975405385391463",
        "post": "5877700484453634587",
        "emojis": "5897501460509234625",
        "users": "5886412370347036129",
        "non-user message": "5929331428780151040",
        "name": "5210683855702354045",
        "post title": "5210683855702354045",
        "buttons": "6181690847961027504",
        "destination": "5350460637182993292",
        "preview": "5228686859663585439",
        "publish": "5271769436091595473",
        "delete draft": "5465665476971471368",
        "remove media": "5465665476971471368",
        "button colour": "5431456208487716895",
        "channel/group": "5469903029144657419",
        "user": "5870994129244131212",
        "same font": "6107391568757397054",
        "open user": "5870994129244131212",
        "try again": "5469770542288478598",
        "open emojis": "5897501460509234625",
        "remove": "5465665476971471368",
        "cancel": "5465665476971471368",
        "normal": "6181690847961027504",
        "styled": "5431456208487716895",
        "post style": "5431456208487716895",
        "button style": "5431456208487716895",
        "text": "5395444784611480792",
        "link": "5375129357373165375",
        "copy": "5377844313575150051",
        "row": "6181690847961027504",
        "button row": "6181690847961027504",
        "no colour": "5240241223632954241",
        "green": "5206607081334906820",
        "blue": "5879785854284599288",
        "red": "5210952531676504517",
    }
    if norm in exact:
        return exact[norm]
    if norm.startswith(("edit button", "edit ")):
        return "5210683855702354045"
    if norm.startswith("remove") or norm.startswith("delete"):
        return "5465665476971471368"
    # Semantic keyword fallbacks: never use the generic sparkle for an unrelated action.
    if norm.startswith(("add ", "new ", "create ")):
        return "5397916757333654639"
    if norm in {"save", "confirm", "continue", "yes", "done"}:
        return "5920052658743283381"
    if norm in {"preview", "view"}:
        return "5228686859663585439"
    if norm in {"publish", "deliver", "delivery"}:
        return "5445284980978621387"
    if norm in {"media", "photo", "video", "animation", "audio", "voice", "document"}:
        return "5375074927252621134"
    if norm in {"destination", "location"}:
        return "5350460637182993292"
    if "channel" in norm or "group" in norm:
        return "5264733042710181045"
    if "user" in norm or "profile" in norm:
        return "5870994129244131212"
    if "emoji" in norm:
        return "5897501460509234625"
    if "font" in norm:
        return "6124975405385391463"
    if "post" in norm:
        return "5877700484453634587"
    if "button" in norm or "row" in norm:
        return "6181690847961027504"
    if "style" in norm or "colour" in norm or "color" in norm:
        return "5431456208487716895"
    if "link" in norm:
        return "5375129357373165375"
    if "copy" in norm:
        return "5377844313575150051"
    if "text" in norm or "name" in norm or "title" in norm or "edit" in norm:
        return "5395444784611480792"
    if "next" in norm or "forward" in norm:
        return "5357080225463149588"
    if "previous" in norm:
        return "5469770542288478598"
    # Final fallback is still Premium-only, but is reserved for truly unknown labels.
    return "6181690847961027504"


def _post_callback_emoji(callback):
    data = str(callback or "")
    mapping = {
        "post_new":"5397916757333654639","post_drafts":"5431721976769027887",
        "p_open":"5424818078833715060","p_name":"5395444784611480792",
        "p_title":"5395444784611480792","p_media":"5843506780931363129",
        "p_buttons":"5395444784611480792","p_emojis":"5874948844935974490",
        "p_dest":"5271604874419647061","p_preview":"5960714428394507968",
        "p_publish":"5424818078833715060","p_delete":"5879896690210639947","p_media_remove":"5879896690210639947",
        "p_btn_add":"5397916757333654639","p_btn_edit":"5395444784611480792",
        "p_btn_emoji":"5874948844935974490","p_btn_del":"5879896690210639947",
        "p_color":"5925001822572908226",
        "p_color_pick":"5925001822572908226","p_dest_type":"5271604874419647061",
        "p_title_emojis":"5874948844935974490","p_title_emojipack":"5874948844935974490",
        "p_be_pick":"5874948844935974490","p_be_set":"5874948844935974490",
        "p_be_clear":"5879896690210639947","p_color_set":"5925001822572908226",
    }
    for prefix, emoji_id in mapping.items():
        if data == prefix or data.startswith(prefix + ":"):
            return emoji_id
    return ""

def _action_style(text):
    value = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    # Apply consistent Telegram button colors to every screen in the bot.
    if re.search(r"\bback\b", value):
        return "primary"
    if re.search(r"\b(cancel|delete|remove|discard|reject|decline)\b", value):
        return "danger"
    if re.search(r"\b(success|proceed|continue|confirm|approve|accept|complete|done|apply|save|publish)\b", value):
        return "success"
    return None

def _fontpost_small_caps_label(value):
    # Translate BOTH uppercase and lowercase ASCII letters. Previously the
    # mapping only converted lowercase, so labels authored as FONT / POST /
    # ACCESS (including /admin panel buttons) remained ordinary capitals.
    small = {
        "a":"ᴀ","b":"ʙ","c":"ᴄ","d":"ᴅ","e":"ᴇ","f":"ғ","g":"ɢ",
        "h":"ʜ","i":"ɪ","j":"ᴊ","k":"ᴋ","l":"ʟ","m":"ᴍ","n":"ɴ",
        "o":"ᴏ","p":"ᴘ","q":"ǫ","r":"ʀ","s":"ꜱ","t":"ᴛ","u":"ᴜ",
        "v":"ᴠ","w":"ᴡ","x":"ˣ","y":"ʏ","z":"ᴢ",
    }
    table = str.maketrans({**small, **{k.upper(): v for k, v in small.items()}})
    return re.sub(r"[A-Za-z]+", lambda m: m.group(0).translate(table), str(value or ""))


_SMALL_CAPS_CONTROL_TRANSLATION = str.maketrans({
    "ᴀ":"a","ʙ":"b","ᴄ":"c","ᴅ":"d","ᴇ":"e","ғ":"f","ɢ":"g","ʜ":"h",
    "ɪ":"i","ᴊ":"j","ᴋ":"k","ʟ":"l","ᴍ":"m","ɴ":"n","ᴏ":"o","ᴘ":"p",
    "ǫ":"q","ʀ":"r","ꜱ":"s","ᴛ":"t","ᴜ":"u","ᴠ":"v","ᴡ":"w","ˣ":"x",
    "ʏ":"y","ᴢ":"z",
})
_SMALL_CAPS_CONTROL_WORDS = {
    "cancel","confirm","back","done","stop","start","next process","batch","multiple","one by one",
    "range","default","480p","720p","1080p","4k","4k uhd","none","yes","no",
    "next","previous","retry","continue","skip","reset",
}


def _fontpost_normalize_control_text(value):
    """Decode only known Small Caps control labels; leave arbitrary user text intact."""
    raw = str(value or "")
    normalized = raw.translate(_SMALL_CAPS_CONTROL_TRANSLATION).strip().casefold()
    return normalized if normalized in _SMALL_CAPS_CONTROL_WORDS else raw


def btn(text, callback=None, url=None, style=None, emoji_key=None, copy_text=None, web_app=None):
    """Text-only UI button, with small-caps label and no emoji entities."""
    raw_label = str(text or "")
    raw_label = re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", "", raw_label, flags=re.I | re.S)
    raw_label = re.sub(r"(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF]|[\uFE0F\u200D\u20E3])", "", raw_label)
    raw_label = re.sub(r"\s+", " ", raw_label).strip()
    action_label = re.sub(r"^(?:✚|❮❮)\s*", "", raw_label).strip()
    if re.match(r"^add(?:\s|$)", action_label, re.I):
        raw_label = "✚ " + action_label
    elif re.search(r"\bback\b", action_label, re.I):
        raw_label = "❮❮ " + action_label
    # Resolve style before Small Caps conversion.
    resolved_style = _action_style(raw_label) or style
    label = ui_format.button_label(raw_label, _fontpost_small_caps_label)
    x = {"text": label or "—"}
    if callback is not None: x["callback_data"] = str(callback)
    elif url is not None: x["url"] = str(url)
    elif copy_text is not None: x["copy_text"] = {"text": str(copy_text)[:256]}
    elif web_app is not None: x["web_app"] = {"url": str(web_app)}
    if resolved_style: x["style"] = resolved_style
    return x

def _title_emoji_panel_get(uid):
    with TITLE_EMOJI_PANELS_LOCK:
        value = TITLE_EMOJI_PANELS.get(int(uid or 0))
        return int(value) if value else None

def _title_emoji_panel_clear(uid, chat_id=None):
    # Emoji browsing is rendered inside the active panel now. Clearing this
    # marker must never delete a Telegram message; /commands is the only
    # operation allowed to replace the persistent panel.
    with TITLE_EMOJI_PANELS_LOCK:
        return TITLE_EMOJI_PANELS.pop(int(uid or 0), None)

def _title_emoji_panel_store(uid, mid):
    with TITLE_EMOJI_PANELS_LOCK:
        old = TITLE_EMOJI_PANELS.get(int(uid or 0))
        TITLE_EMOJI_PANELS[int(uid or 0)] = int(mid or 0)
    return int(old or 0)

def _title_emoji_panel_text():
    packs,_ = _normalize_emoji_pack_records(_emoji_packs())
    return ('<tg-emoji emoji-id="5897501460509234625">⭐️</tg-emoji> EMOJIS\n'
            '━━━━━━━━━━━━━━━━━━\n\n'
            f'Iᴍᴘᴏʀᴛᴇᴅ ᴘᴀᴄᴋs: <code>{len(packs)}</code>\n\n'
            + EMOJI_PACK_INSTRUCTIONS
            + "\n\n" + EMOJI_OWNER_LINE)

def _open_emoji_picker_above_current(uid, chat_id, d, current_text, keyboard):
    # Render the picker in-place. The old implementation briefly created a
    # second message and then restored the first one, violating panel identity.
    return title_emoji_panel(uid, chat_id, d)


def title_emoji_panel(uid, chat_id, d):
    # The emoji pack picker is another page of the same persistent panel.
    # Never send a second panel or delete the active Builder message.
    _title_emoji_panel_clear(uid, chat_id)
    packs, _ = _normalize_emoji_pack_records(_emoji_packs())
    rows = []
    for slug, pack in packs.items():
        if not isinstance(pack, dict):
            continue
        items = pack.get("emojis") or []
        first = items[0] if items and isinstance(items[0], dict) else {}
        emoji_id = str(first.get("custom_emoji_id") or "")
        title = _emoji_pack_display_name(pack, slug)[:45]
        rows.append([btn(title, f"p_title_emojipack:{d['id']}:{_emoji_pack_callback_key(slug)}:1", emoji_key=emoji_id or None)])
    active = _active_panel_for_chat(chat_id)
    mid = int(active[1]) if active and int(active[0]) == int(uid) else 0
    if not mid:
        print(f"TITLE EMOJI PICKER: no active panel uid={uid} chat={chat_id}; refusing to create replacement panel", flush=True)
        return {"ok": False, "description": "Active panel is unavailable; use /commands to open a fresh panel."}
    result = edit(chat_id, mid, _title_emoji_panel_text(), rows, uid=uid)
    if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
        _title_emoji_panel_store(uid, mid)
    return result

def title_emoji_pack_detail(uid, chat_id, d, slug, pack, page=1):
    items = [item for item in (pack.get("emojis") or []) if isinstance(item, dict) and item.get("custom_emoji_id")]
    per_page = 95
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    visible = items[start:start + per_page]
    key = _emoji_pack_callback_key(slug)
    rows, row = [], []
    for item in visible:
        emoji_id = str(item.get("custom_emoji_id"))
        row.append(btn("⠀", copy_text="{"+emoji_id+"}", emoji_key=emoji_id))
        if len(row) == 5:
            rows.append(row); row = []
    if row:
        rows.append(row)
    nav = []
    if page > 1:
        nav.append(btn("Previous", f"p_title_emojipack:{d['id']}:{key}:{page-1}"))
    if page < total_pages:
        nav.append(btn("Next", f"p_title_emojipack:{d['id']}:{key}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("Back", f"p_title_emojis:{d['id']}")])
    text = _emoji_pack_display_html(pack, slug) + "\n\n" + EMOJI_PACK_INSTRUCTIONS + f"\n\nPᴀɢᴇ {page}/{total_pages}"
    mid = _title_emoji_panel_get(uid)
    if not mid:
        return title_emoji_panel(uid, chat_id, d)
    return edit(chat_id, mid, text, rows, uid=None)

def _private_transient_cleanup_snapshot(chat_id, uid=None, keep_ids=None):
    """Atomically detach stale IDs before new prompts can be registered."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return 0, []
    if chat_id <= 0 or chat_id != int(uid or chat_id):
        return chat_id, []
    protected = set(int(x) for x in (keep_ids or []) if int(x or 0))
    protected.update(_auto_panels(chat_id))
    active = _active_panel_for_chat(chat_id)
    if active and int(active[0]) == int(uid or active[0]):
        protected.add(int(active[1]))
    with BUILDER_PREVIEWS_LOCK:
        for record in BUILDER_PREVIEWS.values():
            if int(record.get("chat_id") or 0) == chat_id:
                protected.update(
                    int(x) for x in (record.get("message_ids") or [record.get("message_id")])
                    if int(x or 0)
                )
    # Preserve only the active destination panel. Other feature prompts remain
    # transient and are cleaned as before; the shared picker edits this one panel
    # until CONFIRM/CANCEL, so generic cleanup must not delete it mid-selection.
    for feature in (_forward_feature, _extract_feature, _anime_feature, _change_feature, _auto_feature,
                    _scan_feature, _ongoing_feature, _allpromo_feature):
        states = getattr(feature, "_STATES", None) if feature else None
        if not isinstance(states, dict):
            continue
        feature_state = states.get(int(uid or 0))
        if not isinstance(feature_state, dict):
            continue
        for key in ("destination_prompt_id", "destination_prompt_message_id", "destination_keyboard_message_id", "panel_message_id"):
            value = feature_state.get(key)
            if isinstance(value, (list, tuple, set)):
                protected.update(int(item) for item in value if int(item or 0))
            elif value:
                protected.add(int(value))
    with PRIVATE_TRANSIENT_MESSAGES_LOCK:
        existing = list(dict.fromkeys(PRIVATE_TRANSIENT_MESSAGES.get(chat_id, [])))
        keep = [mid for mid in existing if mid in protected]
        stale = [mid for mid in existing if mid not in protected]
        # New messages sent after this point remain in the registry and are not
        # accidentally included in this cleanup job.
        PRIVATE_TRANSIENT_MESSAGES[chat_id] = keep
    return chat_id, stale


def _delete_private_transient_ids(chat_id, stale):
    failed = []
    for offset in range(0, len(stale), 100):
        batch = stale[offset:offset + 100]
        try:
            result = tg("deleteMessages", {"chat_id": chat_id, "message_ids": batch})
            if not result.get("ok"):
                failed.extend(batch)
                print(f"TRANSIENT CLEANUP ERROR chat={chat_id}: {result}", flush=True)
        except Exception as exc:
            failed.extend(batch)
            print(f"TRANSIENT CLEANUP ERROR chat={chat_id}: {exc}", flush=True)
    if failed:
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            current = PRIVATE_TRANSIENT_MESSAGES.get(chat_id, [])
            PRIVATE_TRANSIENT_MESSAGES[chat_id] = list(dict.fromkeys(current + failed))


def _cleanup_private_transient_messages(chat_id, uid=None, keep_ids=None):
    """Synchronously delete stale prompts; retain IDs when Telegram rejects cleanup."""
    chat_id, stale = _private_transient_cleanup_snapshot(chat_id, uid, keep_ids)
    if chat_id and stale:
        _delete_private_transient_ids(chat_id, stale)


def _schedule_private_transient_cleanup(chat_id, uid=None, keep_ids=None):
    """Queue idempotent cleanup in this single bot process."""
    chat_id, stale = _private_transient_cleanup_snapshot(chat_id, uid, keep_ids)
    if not chat_id or not stale:
        return
    # Only self-contained Telegram message deletion is shared. The user/session
    # state and retry registry remain owned by this process.
    ids = sorted({int(mid) for mid in stale if int(mid or 0)})
    if not ids:
        return
    task_key = "cleanup:%s:%s" % (int(chat_id), ",".join(map(str, ids)))
    try:
        if not supabase:
            raise RuntimeError("MongoDB unavailable")
        _scheduled_task_queue.enqueue(
            supabase.db, task_key, "delete_messages",
            {"chat_id": int(chat_id), "message_ids": ids},
        )
        SCHEDULED_TASK_WAKE.set()
        print(f"SHARED TASK QUEUED type=delete_messages key={task_key}", flush=True)
    except Exception as exc:
        print(f"SHARED TASK ENQUEUE FAILED; using local cleanup: {exc}", flush=True)
        future = CLEANUP_BACKGROUND.submit(_delete_private_transient_ids, chat_id, stale)
        if future.done() and future.exception() is not None:
            _delete_private_transient_ids(chat_id, stale)


def _delete_admin_input_async(chat_id, message_id):
    """Request deletion immediately but do not stall saving/processing the update."""
    try:
        chat_id, message_id = int(chat_id), int(message_id)
    except (TypeError, ValueError):
        return
    if not chat_id or not message_id:
        return
    key = (chat_id, message_id)
    with ADMIN_INPUT_DELETE_LOCK:
        if key in ADMIN_INPUT_DELETE_PENDING:
            return
        ADMIN_INPUT_DELETE_PENDING.add(key)

    def _worker():
        previous = getattr(TG_LOCAL, "admin_input_delete_worker", False)
        TG_LOCAL.admin_input_delete_worker = True
        try:
            result = tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            if not result.get("ok"):
                description = str(result.get("description") or "unknown Telegram error")
                print(
                    f"ADMIN INPUT DELETE FAILED chat={chat_id} message={message_id}: {description}",
                    flush=True,
                )
                if not any(token in description.lower() for token in ("message to delete not found", "message_id_invalid")):
                    with PRIVATE_TRANSIENT_MESSAGES_LOCK:
                        items = PRIVATE_TRANSIENT_MESSAGES.setdefault(chat_id, [])
                        if message_id not in items:
                            items.append(message_id)
        finally:
            TG_LOCAL.admin_input_delete_worker = previous
            with ADMIN_INPUT_DELETE_LOCK:
                ADMIN_INPUT_DELETE_PENDING.discard(key)

    future = ADMIN_DELETE_BACKGROUND.submit(_worker)
    if future.done() and future.exception() is not None:
        with ADMIN_INPUT_DELETE_LOCK:
            ADMIN_INPUT_DELETE_PENDING.discard(key)
        print(f"ADMIN INPUT DELETE QUEUE FULL chat={chat_id} message={message_id}; using synchronous fallback", flush=True)
        tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def _remember_panel(uid, chat_id, message_id):
    if uid:
        with STATE_LOCK:
            panel = (int(chat_id), int(message_id))
            ACTIVE_PANELS[str(uid)] = panel
            ACTIVE_CHAT_PANELS[int(chat_id)] = (str(uid), int(message_id))
        # Once a transient sendMessage is promoted to the persistent panel,
        # remove it from transient cleanup tracking. /commands explicitly
        # deletes the previous panel; ordinary navigation edits this same ID.
        try:
            with PRIVATE_TRANSIENT_MESSAGES_LOCK:
                tracked = PRIVATE_TRANSIENT_MESSAGES.get(int(chat_id), [])
                PRIVATE_TRANSIENT_MESSAGES[int(chat_id)] = [
                    int(mid) for mid in tracked if int(mid) != int(message_id)
                ]
        except Exception:
            pass


def _forget_panel(uid):
    with STATE_LOCK:
        panel = ACTIVE_PANELS.pop(str(uid), None)
        if panel:
            chat_id, message_id = panel
            current = ACTIVE_CHAT_PANELS.get(int(chat_id))
            if current and current[0] == str(uid) and current[1] == int(message_id):
                ACTIVE_CHAT_PANELS.pop(int(chat_id), None)
        return panel

def _panel_uid_for_chat(chat_id):
    with STATE_LOCK:
        item = ACTIVE_CHAT_PANELS.get(int(chat_id))
        return int(item[0]) if item else None


def _active_panel_for_chat(chat_id):
    with STATE_LOCK:
        item = ACTIVE_CHAT_PANELS.get(int(chat_id))
        return (int(item[0]), int(item[1])) if item else None



def _ensure_page_separator(text):
    return ui_format.panel(text)


COMMAND_PANEL_KEY_PREFIX = "fontpost:command_panels:"
# Retain every panel ID whose deletion has not been confirmed. A fixed-size
# history can orphan old panels after repeated Telegram deletion failures.
COMMAND_PANEL_IDS_MEMORY = {}
COMMAND_PANEL_IDS_MEMORY_LOCK = threading.RLock()

def _command_panel_ids_load(chat_id):
    """Load all tracked command-panel IDs, using Supabase only on a cold process/chat."""
    chat_id = int(chat_id)
    with COMMAND_PANEL_IDS_MEMORY_LOCK:
        cached = COMMAND_PANEL_IDS_MEMORY.get(chat_id)
        if cached is not None:
            return list(cached)

    key = COMMAND_PANEL_KEY_PREFIX + str(chat_id)
    value = _setting(key, [])
    # bot_settings is memory-backed. Only tracked owner DM IDs belong in the
    # durable per-user record, so a worker restart need not orphan reports.
    if supabase and chat_id in ADMIN_IDS:
        try:
            record = supabase.db[PROCESS_CANCEL_FENCES_COLLECTION].find_one({"uid": chat_id})
            if record and "panel_ids" in record:
                value = record["panel_ids"]
        except Exception as exc:
            print(f"PANEL IDS LOAD ERROR chat={chat_id} type={type(exc).__name__}", flush=True)
    if not isinstance(value, list):
        value = []

    out = []
    for item in value:
        try:
            if isinstance(item, dict):
                mid = int(item.get("message_id") or 0)
                cid = int(item.get("chat_id") or chat_id)
            else:
                cid = chat_id
                mid = int(item)
            if cid and mid:
                pair = (cid, mid)
                if pair not in out:
                    out.append(pair)
        except Exception:
            continue

    with COMMAND_PANEL_IDS_MEMORY_LOCK:
        COMMAND_PANEL_IDS_MEMORY[chat_id] = list(out)
    return out

def _command_panel_ids_save(chat_id, ids):
    chat_id = int(chat_id)
    clean = []
    for cid, mid in ids:
        try:
            pair = (int(cid), int(mid))
        except Exception:
            continue
        if pair[0] and pair[1] and pair not in clean:
            clean.append(pair)

    with COMMAND_PANEL_IDS_MEMORY_LOCK:
        COMMAND_PANEL_IDS_MEMORY[chat_id] = list(clean)

    if supabase and chat_id in ADMIN_IDS:
        try:
            supabase.db[PROCESS_CANCEL_FENCES_COLLECTION].update_one(
                {"uid": chat_id}, {"$set": {"panel_ids": [mid for cid, mid in clean if cid == chat_id]}},
                upsert=True,
            )
            return True
        except Exception as exc:
            print(f"PANEL IDS SAVE ERROR chat={chat_id} type={type(exc).__name__}", flush=True)
    key = COMMAND_PANEL_KEY_PREFIX + str(chat_id)
    return _save_setting(
        key,
        [{"chat_id": cid, "message_id": mid} for cid, mid in clean],
    )

def _auto_panels(uid):
    if not _auto_feature or uid not in _auto_feature._STATES:
        return set()
    try:
        jobs, _ = _auto_feature._collections()
        panels = jobs.find({"uid": int(uid), "status": "active"}, {"panel_message_id": 1})
        return {int(job["panel_message_id"]) for job in panels if job.get("panel_message_id")}
    except Exception:
        # Never retire a potentially live task report when its state is unavailable.
        return {mid for cid, mid in _command_panel_ids_load(uid) if cid == uid}


def _delete_command_panel_ids(ids, uid):
    """Delete tracked old command panels in as few Telegram calls as possible."""
    grouped = {}
    protected = _auto_panels(uid)
    for chat_id, message_id in ids:
        try:
            cid = int(chat_id)
            mid = int(message_id)
            if cid and mid and (cid != uid or mid not in protected):
                grouped.setdefault(cid, []).append(mid)
        except Exception:
            continue

    failed = [(uid, mid) for mid in protected if (uid, mid) in ids]
    # Telegram accepts at most 100 message IDs per deleteMessages call. Batch
    # the entire history; never silently drop IDs beyond the first batch.
    for chat_id, message_ids in grouped.items():
        unique_ids = list(dict.fromkeys(message_ids))
        for offset in range(0, len(unique_ids), 100):
            batch = unique_ids[offset:offset + 100]
            try:
                result = tg("deleteMessages", {
                    "chat_id": int(chat_id),
                    "message_ids": batch,
                })
                if not result.get("ok"):
                    failed.extend((chat_id, mid) for mid in batch)
                    print(
                        f"COMMAND PANEL OLD DELETE ERROR uid={uid} "
                        f"chat={chat_id} mids={batch} result={result!r}",
                        flush=True,
                    )
            except Exception as exc:
                failed.extend((chat_id, mid) for mid in batch)
                print(
                    f"COMMAND PANEL OLD DELETE ERROR uid={uid} "
                    f"chat={chat_id} mids={batch}: {exc}",
                    flush=True,
                )
    return failed

def command_panel_send(uid, chat_id, text, keyboard=None, *, direct=True):
    """Every slash command starts a fresh panel and removes stale Builder previews."""
    if direct and keyboard:
        keyboard = ui_format.with_back(keyboard, direct=True)
    pending = getattr(TG_LOCAL, "pending_command", None)
    old_ids = _command_panel_ids_load(chat_id)
    active = _active_panel_for_chat(chat_id)
    if active and int(active[0]) == int(uid):
        active_ref = (int(chat_id), int(active[1]))
        if active_ref not in old_ids:
            old_ids.append(active_ref)
    text = _ensure_page_separator(text)
    result = send(chat_id, text, keyboard)
    if result.get("ok") and result.get("result", {}).get("message_id"):
        new_mid = int(result["result"]["message_id"])
        _remember_panel(uid, chat_id, new_mid)
        if direct:
            PAGE_PARENTS.pop(chat_id, None)
            DIRECT_PAGES[chat_id] = _page_key(text)
        if pending and pending["uid"] == uid:
            TG_LOCAL.pending_command = None
            if pending.get("dismiss_keyboard"):
                _dismiss_native_reply_keyboard(chat_id)
            for old_mid in pending["deferred"]:
                if old_mid and old_mid != new_mid:
                    old_ids.append((chat_id, old_mid))
        _builder_preview_clear(uid)

        # Cleanup is intentionally completed before this function returns.
        # The new panel is sent first so a transient Telegram failure cannot
        # leave the user without a usable panel. Old panels are then deleted
        # synchronously, so a new command panel never intentionally leaves
        # the previous command-panel stack visible.
        stale = [
            (cid, mid)
            for cid, mid in old_ids
            if not (int(cid) == int(chat_id) and int(mid) == new_mid)
        ]
        if stale:
            failed = _delete_command_panel_ids(stale, int(uid))
            # Persist every failed deletion for retry on the next /commands call.
            _command_panel_ids_save(chat_id, failed + [(int(chat_id), new_mid)])
        else:
            _command_panel_ids_save(chat_id, [(int(chat_id), new_mid)])
        # Fresh panel first; then synchronously remove only stale bot prompts.
        _cleanup_private_transient_messages(chat_id, uid, keep_ids=[new_mid])
    return result


def command_panel_clear(uid, chat_id):
    """Remove the previous persistent command panel without creating an intro panel."""
    uid, chat_id = int(uid or 0), int(chat_id or 0)
    _builder_preview_clear(uid)
    old_ids = _command_panel_ids_load(chat_id)
    active = _active_panel_for_chat(chat_id)
    if active and int(active[0]) == uid:
        active_ref = (chat_id, int(active[1]))
        if active_ref not in old_ids:
            old_ids.append(active_ref)
    _forget_panel(uid)
    failed = _delete_command_panel_ids(old_ids, uid) if old_ids else []
    _command_panel_ids_save(chat_id, failed)
    _cleanup_private_transient_messages(chat_id, uid)


def _page_key(text):
    first = str(text).strip().split("\n", 1)[0]
    return re.sub(r"[^A-Z0-9]", "", _fontpost_render_ui_text(re.sub(r"<[^>]+>", "", first)).upper())


def _feature_panel_call(feature, method_name, *args):
    """Run a feature handler with private admin prompts bound to the active panel."""
    if not feature or not hasattr(feature, method_name):
        return False
    previous = getattr(TG_LOCAL, "panel_prompt_mode", False)

    title = getattr(feature, "__name__", "").rsplit(".", 1)[-1].replace("_", " ").upper()
    owner = getattr(TG_LOCAL, "process_uid", None)
    generation = _process_generation(owner) if owner else None

    def panel_tg(method, payload=None):
        prior_title = getattr(TG_LOCAL, "feature_title", None)
        prior_task = getattr(TG_LOCAL, "task_chat", None)
        if (owner and generation != _process_generation(owner) and (payload or {}).get("chat_id") == owner
                and not (title == "AUTO" and owner in feature._RUNNING)):
            return {"ok": False, "description": "Workflow superseded"}
        if title == "ANIME" and (payload or {}).get("chat_id") in ADMIN_IDS:
            uid = int(payload["chat_id"])
            state = feature._STATES.get(uid) or {}
            report_id = feature._anime_process_message_id(state)
            if report_id and (state.get("animeT_process") or state.get("queue_task_active")):
                if method == "deleteMessage" and payload.get("message_id") == report_id:
                    return {"ok": True, "result": True}
                markup = payload.get("reply_markup") or {}
                if (method == "sendMessage" and not markup.get("keyboard")
                        and not payload.get("_new_task_report") and not getattr(TG_LOCAL, "opening_feature", False)
                        and payload.get("text") not in {"", "\u2063"}):
                    method = "editMessageText"
                    payload = dict(payload, message_id=report_id)
        TG_LOCAL.feature_title = {"FORWARD": "COPY MESSAGES"}.get(title, title)
        if title.lower() in TASK_FEATURES:
            TG_LOCAL.task_chat = owner or (payload or {}).get("chat_id")
        prior = getattr(TG_LOCAL, "panel_prompt_mode", False)
        TG_LOCAL.panel_prompt_mode = True
        try:
            return tg(method, payload)
        finally:
            TG_LOCAL.panel_prompt_mode = prior
            TG_LOCAL.feature_title = prior_title
            TG_LOCAL.task_chat = prior_task

    # Pass the scoped transport into modules too, so background worker threads
    # keep editing the same panel after the initial handler has returned.
    panel_args = tuple(panel_tg if arg is tg else arg for arg in args)
    TG_LOCAL.panel_prompt_mode = True
    try:
        return getattr(feature, method_name)(*panel_args)
    finally:
        TG_LOCAL.panel_prompt_mode = previous


def panel_send(uid, chat_id, text, keyboard=None):
    # Reuse the runtime panel first, then recover the last persisted panel after
    # a process restart. Only /commands intentionally creates a fresh panel.
    old = _active_panel_for_chat(chat_id)
    if not old:
        try:
            history = _command_panel_ids_load(chat_id)
            if history and int(history[-1][0]) == int(chat_id):
                old = (int(uid), int(history[-1][1]))
        except Exception as exc:
            print(f"PANEL RECOVERY ERROR chat={chat_id}: {exc}", flush=True)
    if old and int(old[0]) == int(uid):
        return edit(chat_id, old[1], text, keyboard, uid=uid)
    result = send(chat_id, text, keyboard)
    if result.get("ok") and result.get("result", {}).get("message_id"):
        new_mid = int(result["result"]["message_id"])
        _remember_panel(uid, chat_id, new_mid)
        try:
            _command_panel_ids_save(chat_id, [(int(chat_id), new_mid)])
        except Exception as exc:
            print(f"PANEL PERSIST ERROR chat={chat_id} message={new_mid}: {exc}", flush=True)
    return result

def edit(chat_id, message_id, text, keyboard=None, uid=None, entities=None):
    if uid is None:
        uid = _panel_uid_for_chat(chat_id)
    active = _active_panel_for_chat(chat_id)
    if active and int(active[1]) == int(message_id):
        if not keyboard or (ui_format.is_notice(text) and all(
                ui_format.is_back(b) or "try again" in str(b.get("text", "")).translate(ui_format.SMALL).lower()
                for row in keyboard for b in row)):
            return send(chat_id, text, **({"entities": entities} if entities else {}))
        key = _page_key(text)
        parent = PAGE_PARENTS.get(chat_id)
        root = key.startswith("POSTBUILDER") and "ᴡᴏʀᴋsᴘᴀᴄᴇ" in str(text) or key == "PREMIUMPOSTS"
        direct = root or (DIRECT_PAGES.get(chat_id) == key and key in {"POST", "FONT", "BOTSETTINGS", "EDITPOST", "REPLACEMEDIA"} and
                          not any(str(b.get("callback_data","")).startswith(("rm:back","rm:new")) or (key == "FONT" and b.get("callback_data") == "font") for row in keyboard for b in row))
        if root:
            PAGE_PARENTS.pop(chat_id, None)
            DIRECT_PAGES.pop(chat_id, None)
        fallback = parent or "root"
        if not any(ui_format.is_back(b) for row in keyboard for b in row):
            fallback = next((b["callback_data"] for row in keyboard for b in row
                             if "cancel" in str(b.get("text") or "").translate(ui_format.SMALL).lower()
                             and b.get("callback_data", "").startswith(("p_open:", "post", "p_buttons:"))), fallback)
        keyboard = ui_format.with_back(keyboard, fallback, direct)
        text = _ensure_page_separator(text)
    if keyboard is not None:
        text = _fontpost_render_ui_text(_ensure_page_separator(text))
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if "POST BUILDER" in str(text) and "cʜᴏᴏsᴇ ᴀ ᴡᴏʀᴋsᴘᴀᴄᴇ." in str(text):
        payload["link_preview_options"] = {"is_disabled": True}
        payload["disable_web_page_preview"] = True
    if entities:
        payload["entities"] = entities
    if "<tg-emoji" in str(text) or re.search(r"<(?:a|b|strong|i|em|u|ins|s|strike|del|code|pre|tg-spoiler|blockquote)\b", str(text)):
        payload["parse_mode"] = "HTML"
    elif "`" in str(text):
        payload["parse_mode"] = "Markdown"
    if keyboard is not None:
        payload["reply_markup"] = kb(keyboard)
    else:
        # A page with no inline keyboard must clear the previous page's buttons.
        # Existing buttons are otherwise edited in place by editMessageText.
        payload["reply_markup"] = {"inline_keyboard": []}
    r = tg("editMessageText", payload)
    if not r.get("ok") and "message is not modified" not in str(r.get("description", "")).lower():
        # First retry the SAME Telegram message without formatting. This keeps
        # the panel in place when a custom-emoji/HTML entity makes an edit fail.
        if "parse" in str(r.get("description", "")).lower() and (payload.get("parse_mode") or entities):
            plain = re.sub(r"<tg-emoji\\b[^>]*>(.*?)</tg-emoji>", r"\\1", str(text), flags=re.I | re.S)
            plain = re.sub(r"<[^>]+>", "", plain)
            plain = re.sub(r"[\\U0001F000-\\U0001FAFF\\u2600-\\u27BF\\u2B00-\\u2BFF]", "", plain).strip()
            retry_payload = {"chat_id": chat_id, "message_id": message_id, "text": plain}
            if keyboard is not None:
                retry_payload["reply_markup"] = kb(keyboard)
            else:
                retry_payload["reply_markup"] = {"inline_keyboard": []}
            r = tg("editMessageText", retry_payload)
            if r.get("ok") or "message is not modified" in str(r.get("description", "")).lower():
                if uid:
                    _remember_panel(uid, chat_id, message_id)
                return r

        # Panel contract: never replace a panel by deleting it and sending a
        # new one. If Telegram refuses both edit attempts, preserve the original
        # message and surface the failure in logs for diagnosis.
        print(
            f"PANEL EDIT FAILED; preserved existing panel chat={chat_id} "
            f"message_id={message_id}: {r.get('description', 'unknown Telegram error')}",
            flush=True,
        )
        return r
    if r.get("ok") and message_id and uid:
        _remember_panel(uid, chat_id, message_id)
    return r


def send(chat_id, text, keyboard=None, **extra):
    if keyboard is not None:
        text=_ensure_page_separator(text)
        text=_fontpost_render_ui_text(text)
    payload={"chat_id":chat_id,"text":text,**extra}
    if "POST BUILDER" in str(text) and "cʜᴏᴏsᴇ ᴀ ᴡᴏʀᴋsᴘᴀᴄᴇ." in str(text):
        payload["link_preview_options"] = {"is_disabled": True}
        payload["disable_web_page_preview"] = True
    if "<tg-emoji" in str(text) or re.search(r"<(?:a|b|strong|i|em|u|ins|s|strike|del|code|pre|tg-spoiler|blockquote)\b",str(text)):
        payload.setdefault("parse_mode","HTML")
    if keyboard is not None: payload["reply_markup"]=kb(keyboard)
    return tg("sendMessage",payload)

# ---------------------------------------------------------------------------
# /caption: turn one Anime Catalog Format 1 input into three ordered channel posts.
# This feature is deliberately self-contained and does not modify other workflows.
# ---------------------------------------------------------------------------
_CAPTION_DESTINATION = -1004409931910
_CAPTION_DIVIDER = "──────────────────────"

def _caption_html_escape(value):
    return html_lib.escape(str(value or ""), quote=False)

def _caption_parse_input(raw):
    lines = str(raw or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Separators are optional: Telegram copy/paste may omit or convert them.
    divider_re = re.compile(r"^[\s\u2500-\u257f\u2580-\u259f\-_=~.\u2015\u2014]+$")
    divider_indices = [i for i, line in enumerate(lines) if line.strip() and divider_re.fullmatch(line.strip())]
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    if not nonempty:
        return None, "Please send the caption text."
    if len(divider_indices) >= 2:
        first, second = divider_indices[:2]
        title = "\n".join(lines[:first]).strip()
        field_lines = [line.rstrip() for line in lines[first + 1:second] if line.strip()]
        synopsis = "\n".join(lines[second + 1:]).strip()
    else:
        # Fallback layout: title first, labeled detail lines next, synopsis last.
        title_index = nonempty[0]
        title = lines[title_index].strip()
        title = re.sub(r"^\s*[‣▸▶➤•]*\s*", "", title, count=1).strip()
        remaining = [line.rstrip() for line in lines[title_index + 1:] if line.strip() and not divider_re.fullmatch(line.strip())]
        field_pattern = re.compile(r"^\s*[•*▪‣▸➤-]?\s*[^:：]{1,48}\s*[:：]", re.I)
        split_at = next((i for i, line in enumerate(remaining) if not field_pattern.match(line)), len(remaining))
        field_lines = remaining[:split_at]
        synopsis = "\n".join(remaining[split_at:]).strip()
    title = re.sub(r"^\s*[‣▸▶➤•]*\s*", "", title, count=1).strip()
    if not title or not field_lines:
        return None, "Anime title and details are required. Please keep the title and labeled detail lines."
    small_caps = str.maketrans({
        "ᴍ":"m", "ᴏ":"o", "ᴠ":"v", "ɪ":"i", "ᴇ":"e", "ᴀ":"a",
        "ᴜ":"u", "ᴛ":"t", "ɴ":"n", "ᴘ":"p", "ʟ":"l", "ᴄ":"c",
        "ʜ":"h", "ʀ":"r", "ᴅ":"d", "ʙ":"b", "ғ":"f", "ɢ":"g",
        "ʏ":"y", "ᴡ":"w", "ᴋ":"k", "ᴊ":"j", "ᴢ":"z",
    })
    season_value = ""
    season_display = ""
    episode_value = ""
    is_movie = False
    for line in field_lines:
        normalized = line.translate(small_caps)
        try:
            import unicodedata
            normalized = unicodedata.normalize("NFKC", normalized)
        except Exception:
            pass
        normalized = normalized.strip().lstrip("•*▪‣▸➤-").strip()
        low = normalized.casefold()
        season_match = re.search(r"\bseason(?:\s*(?:number|no\.?))?\s*[:：#\-]?\s*([\d\s&+,-]+)", low)
        movie_match = re.search(r"\bmovie\s*[:：#\-]?\s*(.+)$", normalized, re.I)
        episode_match = re.search(r"\b(?:total\s*)?episodes?(?:\s*(?:count|number|no\.?))?\s*[:：#\-]?\s*(\d+)", low)
        if movie_match:
            movie_value = movie_match.group(1).strip()
            is_movie, season_value = True, movie_value
            season_display = movie_value
        elif season_match:
            season_value = re.sub(r"\s+", "", season_match.group(1)).strip("&+,-")
            display_match = re.search(r"(?i)season(?:\s*(?:number|no\.?))?\s*[:：#\-]?\s*([\d\s&+,-]+)", normalized)
            season_display = re.sub(r"\s+", "", display_match.group(1)).strip("&+,-") if display_match else season_value
        if episode_match:
            episode_value = episode_match.group(1)
    if not season_value:
        return None, "Season or Movie number was not found. Please include a Season: 03 or Movie: 01 field."
    if not episode_value:
        return None, "Episode count was not found. Please include Episodes: 25 (or 01 for a movie)."
    if is_movie:
        episode_value = "01"
    return {
        "title": title, "fields": field_lines, "synopsis": synopsis,
        "season": season_value, "season_display": season_display or season_value, "episodes": episode_value, "is_movie": is_movie,
        "label": "Movie" if is_movie else "Season",
    }, None

def _caption_build_formats(parsed):
    title = _caption_html_escape(parsed["title"])
    quoted_title = f"<blockquote><b>‣ {title}</b></blockquote>"
    details = "\n".join(f"<b>{_caption_html_escape(line)}</b>" for line in parsed["fields"])
    synopsis = _caption_html_escape(parsed["synopsis"])
    if parsed["is_movie"]:
        # Preserve supplied field order for Format 1; remove the Episodes field
        # and use the movie title (not a numeric movie index) in the Movie field.
        movie_title = _caption_html_escape(parsed["season_display"])
        movie_fields = []
        duration_value = ""
        for line in parsed["fields"]:
            norm = line.translate(str.maketrans({"ᴍ":"m","ᴏ":"o","ᴠ":"v","ɪ":"i","ᴇ":"e","ᴀ":"a","ᴜ":"u","ᴛ":"t","ɴ":"n","ᴘ":"p","ʟ":"l","ᴄ":"c","ʜ":"h","ʀ":"r","ᴅ":"d","ʙ":"b","ғ":"f","ɢ":"g","ʏ":"y","ᴡ":"w","ᴋ":"k","ᴊ":"j","ᴢ":"z"})).lower()
            norm = re.sub(r"^\s*[•*▪‣▸➤-]\s*", "", norm)
            if norm.startswith("movie:"):
                movie_fields.append(f"<b>• 𝐌ᴏᴠɪᴇ: {movie_title}</b>")
            elif norm.startswith("episodes:"):
                continue
            elif norm.startswith("duration:"):
                duration_value = line.split(":", 1)[1].strip()
                movie_fields.append(f"<b>{_caption_html_escape(line)}</b>")
            else:
                movie_fields.append(f"<b>{_caption_html_escape(line)}</b>")
        format1 = f"{quoted_title}\n{_CAPTION_DIVIDER}\n" + "\n".join(movie_fields) + f"\n{_CAPTION_DIVIDER}"
        if synopsis:
            format1 += f"\n<blockquote expandable><b>{synopsis}</b></blockquote>"
        format2 = (
            f"<b>‣ {title}\n{_CAPTION_DIVIDER}\n• 𝐌ᴏᴠɪᴇ: {movie_title}\n"
            f"• 𝐃ᴜʀᴀᴛɪᴏɴ: {_caption_html_escape(duration_value)}\n"
            f"• 𝐀ᴜᴅɪᴏ: Hindi #Official\n• 𝐐ᴜᴀʟɪᴛʏ: {{qualityD}}\n"
            f"{_CAPTION_DIVIDER}\nPresented By @LexiAnime</b>"
        )
        return [format1, format2]
    season_line = f"➥ 𝐒ᴇᴀsᴏɴ: {parsed['season']}"
    format1 = f"{quoted_title}\n{_CAPTION_DIVIDER}\n{details}\n{_CAPTION_DIVIDER}"
    if synopsis:
        format1 += f"\n<blockquote expandable><b>{synopsis}</b></blockquote>"
    format2 = (
        f"<b>‣ {title}\n{_CAPTION_DIVIDER}\n{season_line}\n"
        f"➥ 𝐄ᴘɪsᴏᴅᴇ: {{0count}}\n➥ 𝐀ᴜᴅɪᴏ: Hindi #Official\n"
        f"➥ 𝐐ᴜᴀʟɪᴛʏ: {{qualityD}}\n{_CAPTION_DIVIDER}\n◉ Presented By: @LexiAnime</b>"
    )
    format3 = (
        f"{quoted_title}\n<b>{_CAPTION_DIVIDER}\n{season_line}\n"
        f"➥ 𝐄ᴘɪsᴏᴅᴇ: {{0count}}\n➥ 𝐀ᴜᴅɪᴏ: Hindi #Official\n"
        f"➥ 𝐐ᴜᴀʟɪᴛʏ: 480p | 720p | 1080p\n{_CAPTION_DIVIDER}</b>\n"
        f"<blockquote><b>◉ Presented By: @LexiAnime</b></blockquote>"
    )
    return [format1, format2, format3]


def _caption_build_season_message(parsed):
    """Canonical plain Season/Movie starter used by /caption and /auto."""
    label = "𝐌ᴏᴠɪᴇ:" if parsed.get("is_movie") else "𝐒ᴇᴀsᴏɴ:"
    return "<b><i>" + label + " " + _caption_html_escape(parsed.get("season_display") or parsed.get("season") or "") + "</i></b>"


def _caption_build_episode_message(count_token="{0count}"):
    """Canonical Episode counter message used between /caption formats 2 and 3."""
    return "<b><i>Episode " + str(count_token) + "</i></b>"


_CAPTION_FAKE_BUTTONS = {
    "inline_keyboard": [
        [
            {"text": "480p [SD]", "url": "http://t.me/LexiAnime", "style": "danger", "_preserve_button_content": True},
            {"text": "720p [HD]", "url": "http://t.me/LexiAnime", "style": "danger", "_preserve_button_content": True},
        ],
        [{"text": "1080p [FHD]", "url": "http://t.me/LexiAnime", "style": "danger", "_preserve_button_content": True}],
    ]
}

def _caption_tg_retry(method, payload):
    """Never skip caption workflow calls on Telegram 429; wait the exact retry_after and retry."""
    while True:
        result = tg(method, payload)
        if result.get("ok"):
            return result
        parameters = result.get("parameters") or {}
        retry_after = parameters.get("retry_after")
        is_flood = int(result.get("error_code") or 0) == 429 or retry_after is not None
        if not is_flood:
            return result
        try:
            wait_seconds = max(1, int(retry_after or 1))
        except (TypeError, ValueError):
            wait_seconds = 1
        print(f"CAPTION FLOOD WAIT: method={method} wait={wait_seconds}s; retrying same operation", flush=True)
        time.sleep(wait_seconds)


def _caption_deliver(chat_id, parsed, media):
    formats = _caption_build_formats(parsed)
    is_photo = bool(media and media.get("type") == "photo")
    limit = 1024 if is_photo else 4096
    continuation = None

    # Telegram photo captions are limited to 1024 characters. Preserve the full
    # synopsis by splitting it into a continuation message if Format 1 exceeds
    # that limit, while still attaching the source photo to each of the 3 formats.
    if is_photo and len(formats[0]) > limit:
        synopsis_match = re.search(r"\n<blockquote expandable><b>(.*?)</b></blockquote>$", formats[0], re.S)
        if synopsis_match:
            continuation = "<blockquote expandable><b>" + synopsis_match.group(1) + "</b></blockquote>"
            formats[0] = formats[0][:synopsis_match.start()]
        if len(formats[0]) > limit:
            return False, "Format 1 details exceed Telegram's 1024-character photo-caption limit. Please shorten the details; nothing was sent."
    def _visible_len(value):
        plain = re.sub(r"<[^>]+>", "", str(value))
        return len(html_lib.unescape(plain))
    if any(_visible_len(text) > limit for text in formats):
        return False, f"A format exceeds Telegram's {limit}-character limit after formatting. Nothing was sent."
    for index, text in enumerate(formats, 1):
        payload = {"chat_id": _CAPTION_DESTINATION, "parse_mode": "HTML"}
        if (index == 1 and parsed["is_movie"]) or index == 3:
            payload["reply_markup"] = _CAPTION_FAKE_BUTTONS
        if is_photo:
            payload.update({"photo": media["file_id"], "caption": text})
            result = _caption_tg_retry("sendPhoto", payload)
        else:
            payload["text"] = text
            result = _caption_tg_retry("sendMessage", payload)
        print("CAPTION DELIVERY: format=%s media=%s ok=%s error=%s" % (index, "photo" if is_photo else "text", bool(result.get("ok")), str(result.get("description") or "")[:250]), flush=True)
        if not result.get("ok"):
            description = str(result.get("description") or "Telegram delivery failed")
            return False, f"Delivery stopped at Format {index}: {description}. Earlier formats may already have been delivered."
        if index == 1:
            first_message_id = int((result.get("result") or {}).get("message_id") or 0)
            if first_message_id:
                # Explicitly pin the just-delivered first format. Telegram requires
                # channel admin rights (edit messages) or group pin permission.
                pin_result = _caption_tg_retry("pinChatMessage", {
                    "chat_id": _CAPTION_DESTINATION,
                    "message_id": first_message_id,
                    "disable_notification": True,
                })
                pin_ok = bool(pin_result.get("ok"))
                pin_error = str(pin_result.get("description") or "")
                print("CAPTION PIN: chat=%s message=%s ok=%s error=%s" % (
                    _CAPTION_DESTINATION, first_message_id, pin_ok, pin_error[:250]
                ), flush=True)
                if not pin_ok:
                    parsed["_caption_pin_warning"] = pin_error or "Telegram pin request failed"
            else:
                parsed["_caption_pin_warning"] = "Format 1 message_id missing from Telegram send result"
                print("CAPTION PIN: Format 1 sent but message_id unavailable", flush=True)
        if index == 1 and continuation:
            cont_result = _caption_tg_retry("sendMessage", {"chat_id": _CAPTION_DESTINATION, "text": continuation, "parse_mode": "HTML"})
            if not cont_result.get("ok"):
                description = str(cont_result.get("description") or "Telegram continuation failed")
                return False, f"Format 1 photo sent, but synopsis continuation failed: {description}. Remaining formats stopped."
        # Place the episode counter between Format 2 and Format 3, not after
        # all three formats. This preserves the requested post sequence.
        if index == 2:
            episode_result = _caption_tg_retry("sendMessage", {"chat_id": _CAPTION_DESTINATION, "text": _caption_build_episode_message(), "parse_mode": "HTML"})
            if not episode_result.get("ok"):
                description = str(episode_result.get("description") or "Episode counter delivery failed")
                return False, f"Formats 1 and 2 sent, but episode counter failed: {description}. Format 3 stopped."
    return True, f"All {len(formats)} formats and episode counter were sent in order."

def _caption_feature_handle(msg, uid, chat_id):
    if not is_admin(uid) or str((msg.get("chat") or {}).get("type") or "") != "private":
        return False
    incoming = str(msg.get("text") or msg.get("caption") or "").strip()
    command = incoming.split(maxsplit=1)[0].split("@", 1)[0].lower() if incoming.startswith("/") else ""
    if command == "/caption":
        _set_session(uid, {"flow": "caption", "step": "input"})
        tg("sendMessage", {"chat_id": chat_id, "text": "Send each Format 1 message separately (text or photo with caption). I will immediately deliver its three formats in order, then wait for the next message. No confirmation is needed. Use /cancel to stop."})
        return True
    state = _session(uid)
    if state.get("flow") != "caption" or state.get("step") != "input":
        return False
    if command in {"/cancel", "/stop"}:
        _clear_session(uid)
        send(chat_id, "Caption workflow cancelled.")
        return True
    if not incoming:
        send(chat_id, "Please send Format 1 as text or as an image caption.")
        return True
    parsed, error = _caption_parse_input(incoming)
    if error:
        send(chat_id, error)
        return True
    media = extract_media(msg)
    if media and media.get("type") != "photo":
        send(chat_id, "Only a photo attachment is supported for this caption workflow. Please resend as an image.")
        return True
    _caption_tg_retry("sendMessage", {"chat_id": _CAPTION_DESTINATION, "text": _caption_build_season_message(parsed), "parse_mode": "HTML"})
    try:
        ok, result_text = _caption_deliver(chat_id, parsed, media)
    except Exception as caption_delivery_exc:
        print(f"CAPTION DELIVERY ERROR uid={uid}: {type(caption_delivery_exc).__name__}: {caption_delivery_exc}", flush=True)
        traceback.print_exc()
        send(chat_id, "Caption delivery encountered an error. Check the Render logs and retry this input.")
        return True
    if not ok:
        send(chat_id, result_text)
    else:
        # Notify the sender first; only then remove the original Format 1
        # input (including its attached photo). Cleanup is best-effort.
        pin_warning = parsed.get("_caption_pin_warning")
        if pin_warning:
            send(chat_id, "<i>Formats delivered, but Format 1 could not be pinned. Check bot admin pin permissions in the destination.</i>")
        else:
            send(chat_id, "<i>Successfully delivered. Send the next one.</i>")
        source_message_id = int(msg.get("message_id") or 0)
        if source_message_id:
            cleanup_result = tg("deleteMessage", {"chat_id": chat_id, "message_id": source_message_id})
            print("CAPTION INPUT CLEANUP: chat=%s message=%s ok=%s error=%s" % (
                chat_id, source_message_id, bool(cleanup_result.get("ok")),
                str(cleanup_result.get("description") or "")[:200]
            ), flush=True)
    # Keep the /caption session open to accept the next independent message.
    # Each input gets its own contiguous three-message delivery sequence.
    return True

def _settings_row(key):
    key = str(key)
    now = time.time()
    with CACHE_LOCK:
        cached = SETTINGS_CACHE.get(key)
        if cached and now - cached[0] < CACHE_TTL:
            return copy.deepcopy(cached[1])
    if not supabase:
        return None
    try:
        rows = supabase.table("bot_settings").select("key,value").eq("key", key).limit(1).execute().data or []
        value = rows[0].get("value") if rows else None
        with CACHE_LOCK:
            SETTINGS_CACHE[key] = (time.time(), copy.deepcopy(value))
        return copy.deepcopy(value)
    except Exception as exc:
        print(f"SETTINGS GET ERROR ({key}): {exc}", flush=True)
        return None


def _setting(key, default=None):
    value = _settings_row(key)
    return default if value is None else value


def _save_setting(key, value, actor_uid=None):
    if not supabase:
        return False
    key = str(key)
    if key == "emoji_packs":
        return False
    try:
        supabase.table("bot_settings").upsert({
            "key": key,
            "value": value,
            "updated_by": int(actor_uid) if actor_uid else None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict="key").execute()
        with CACHE_LOCK:
            SETTINGS_CACHE[key] = (time.time(), copy.deepcopy(value))
        return True
    except Exception as exc:
        print(f"SETTINGS SAVE ERROR ({key}): {exc}", flush=True)
        return False


def _purge_retired_storage():
    if not supabase:
        return
    try:
        supabase.table("bot_settings").delete().eq("key", "emoji_packs").execute()
        with CACHE_LOCK:
            SETTINGS_CACHE.pop("emoji_packs", None)
    except Exception as exc:
        print(f"LEGACY EMOJI SETTING CLEANUP ERROR: {exc}", flush=True)
    try:
        # This collection was only an audit trail; user notifications are sent
        # directly and no activity history is retained going forward.
        supabase.table("bot_activity").delete().execute()
    except Exception as exc:
        print(f"LEGACY ACTIVITY HISTORY CLEANUP ERROR: {exc}", flush=True)


_purge_retired_storage()


def _source_keyboard_key(chat_id, message_id):
    return f"{int(chat_id)}:{int(message_id)}"


def _store_source_keyboard(chat_id, message_id, markup):
    try:
        chat_id = int(chat_id)
        message_id = int(message_id)
        key = _source_keyboard_key(chat_id, message_id)
        keyboard = markup.get("inline_keyboard") if isinstance(markup, dict) else None
        if not keyboard:
            return
        payload = {
            "key": key,
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": {"inline_keyboard": keyboard},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if supabase:
            supabase.table("bot_source_keyboards").upsert(payload, on_conflict="key").execute()
    except Exception as exc:
        print(f"SOURCE KEYBOARD SAVE ERROR: {exc}", flush=True)


def _save_source_keyboard(msg):
    chat = msg.get("chat") or {}
    if str(chat.get("type") or "") != "channel":
        return
    try:
        chat_id = int(chat.get("id"))
        message_id = int(msg.get("message_id"))
        markup = msg.get("reply_markup")
        if isinstance(markup, dict) and markup.get("inline_keyboard"):
            _store_source_keyboard(chat_id, message_id, markup)
        elif msg.get("edit_date") and supabase:
            # A keyboard removed by an edited_channel_post must not be restored
            # later from stale cached data.
            supabase.table("bot_source_keyboards").delete().eq(
                "key", _source_keyboard_key(chat_id, message_id)
            ).execute()
    except Exception as exc:
        print(f"SOURCE KEYBOARD SAVE ERROR: {exc}", flush=True)


def _lookup_source_keyboard(chat_id, message_id):
    if not supabase:
        return None
    key = _source_keyboard_key(chat_id, message_id)
    rows = supabase.table("bot_source_keyboards").select("reply_markup").eq("key", key).limit(1).execute().data or []
    if not rows or not isinstance(rows[0].get("reply_markup"), dict):
        return None
    return rows[0]["reply_markup"]


def _lookup_source_keyboards(chat_id, first_id, last_id):
    """Bulk-load saved keyboards in bounded batches to avoid per-message DB calls."""
    if not supabase or int(last_id) < int(first_id):
        return {}
    found = {}
    first_id, last_id = int(first_id), int(last_id)
    for offset in range(first_id, last_id + 1, 200):
        keys = [_source_keyboard_key(chat_id, mid) for mid in range(offset, min(last_id + 1, offset + 200))]
        rows = supabase.table("bot_source_keyboards").select("key,reply_markup").in_("key", keys).execute().data or []
        for row in rows:
            markup = row.get("reply_markup")
            if isinstance(markup, dict) and markup.get("inline_keyboard"):
                try:
                    found[int(str(row.get("key") or "").rsplit(":", 1)[1])] = markup
                except (TypeError, ValueError, IndexError):
                    continue
    return found


PAGE_TEXT_DEFINITIONS = {
    "admin_root": ("ADMIN", '<b>POST BUILDER {bot_mention}</b>\n\n<i>Create, import, edit, format, preview, and publish posts using the controls available below.</i>\n\n<i>cʜᴏᴏsᴇ ᴀ ᴡᴏʀᴋsᴘᴀᴄᴇ.</i>', []),
    "user_root": ("USER PANEL", "<tg-emoji emoji-id=\"5807891773946598031\">❤</tg-emoji> PREMIUM POSTS\n━━━━━━━━━━━━━━━━━━\n\nCʜᴏᴏsᴇ ᴀ ᴡᴏʀᴋsᴘᴀᴄᴇ.", []),
    "nonuser_message": ("NON-USER MESSAGE", "<tg-emoji emoji-id=\"5929331428780151040\">🚫</tg-emoji> NON-USER MESSAGE\n\nCᴜʀʀᴇɴᴛ Mᴇssᴀɢᴇ:\n{Current Message}", ["Current Message"]),
    "font_menu": ("FONT", "<tg-emoji emoji-id=\"6107391568757397054\">🔄</tg-emoji> FONT\n━━━━━━━━━━━━━━━━━━\n\n<tg-emoji emoji-id=\"5258477770735885832\">📄</tg-emoji> {Font Count} FONT STYLES\n\nSelect a font style.", ["Font Count"]),
    "font_prompt": ("FONT INPUT", "<tg-emoji emoji-id=\"6107391568757397054\">🔄</tg-emoji> FONT\n\nSᴇʟᴇᴄᴛᴇᴅ: {Selected Style}\n\nSend the text to format.", ["Selected Style"]),
    "font_result": ("FONT — RESULT", "<tg-emoji emoji-id=\"6107391568757397054\">🔄</tg-emoji> FONT RESULT\n━━━━━━━━━━━━━━━━━━\n\nChoose an action.", []),
    "post_menu": ("POST", "<tg-emoji emoji-id=\"5424818078833715060\">✈️</tg-emoji> POST\n━━━━━━━━━━━━━━━━━━\n\nCreate, edit, preview, and publish posts.", []),
    "post_builder": ("BUILDER", "<tg-emoji emoji-id=\"5424818078833715060\">❤</tg-emoji> POST BUILDER\n\nNᴀᴍᴇ: {Post Name}\nDᴇsᴛɪɴᴀᴛɪᴏɴ: {Destination}\n\n<b>──────────────────────</b>", ["Post Name","Destination"]),
    "drafts_menu": ("DRAFTS", "<tg-emoji emoji-id=\"5431721976769027887\">📂</tg-emoji> DRAFTS\n\n{Draft Count} sᴀᴠᴇᴅ ᴅʀᴀғᴛ's.", ["Draft Count"]),
    "media_menu": ("MEDIA", "<tg-emoji emoji-id=\"5843506780931363129\">🖼</tg-emoji> MEDIA\n\nCurrent media: {Media Type}\n\nSend or remove media.", ["Media Type"]),
    "buttons_menu": ("BUTTONS", "<tg-emoji emoji-id=\"5395444784611480792\">🔘</tg-emoji> BUTTONS\n\nRows: {Button Rows} | Buttons: {Button Count}\n\nAdd, edit, arrange, or remove buttons.", ["Button Rows","Button Count"]),
    "colour_menu": ("BUTTON STYLE", "<tg-emoji emoji-id=\"5925001822572908226\">🎨</tg-emoji> BUTTON STYLE\n\nSelect a button to change its style.", []),
    "colour_picker": ("BUTTON STYLE", "<tg-emoji emoji-id=\"5925001822572908226\">🎨</tg-emoji> BUTTON STYLE\n\nBᴜᴛᴛᴏɴ: {Button Name}\nCᴜʀʀᴇɴᴛ: {Current Style}", ["Button Name","Current Style"]),
    "destination_menu": ("DESTINATION", "<tg-emoji emoji-id=\"5271604874419647061\">📍</tg-emoji> DESTINATION\n━━━━━━━━━━━━━━━━━━\n\nTʏᴘᴇ: {Destination Type}\nID: {Destination ID}\n\nSet the Telegram destination ID.", ["Destination Type","Destination ID"]),
    "preview": ("POST PREVIEW", "<tg-emoji emoji-id=\"5960714428394507968\">👁‍🗨</tg-emoji> POST PREVIEW\n━━━━━━━━━━━━━━━━━━", []),
    "users_menu": ("USERS", "<tg-emoji emoji-id=\"5870772616305839506\">👥</tg-emoji> USERS\n━━━━━━━━━━━━━━━━━━\n\nManage authorised users, access, and saved drafts.", []),
    "users_add_menu": ("ADD USER", "<tg-emoji emoji-id=\"5397916757333654639\">➕</tg-emoji> ADD USER\n━━━━━━━━━━━━━━━━━━\n\nGrant access using a numeric Telegram user ID.", []),
    "users_add_id": ("ADD USER — ID", "<tg-emoji emoji-id=\"5397916757333654639\">➕</tg-emoji> ADD USER\n\nSend the numeric Telegram user ID.", []),
    "users_list": ("USER LIST", "<tg-emoji emoji-id=\"5870994129244131212\">👤</tg-emoji> USER'S LIST\n━━━━━━━━━━━━━━━━━━\n\nAᴜᴛʜᴏʀɪᴢᴇᴅ ᴜsᴇʀs: {User Count}", ["User Count"]),
    "user_details": ("USER DETAILS", "<tg-emoji emoji-id=\"5870994129244131212\">👤</tg-emoji> USER DETAILS\n━━━━━━━━━━━━━━━━━━\n\nNᴀᴍᴇ: {Name}\nUsᴇʀɴᴀᴍᴇ: {Username}\nTᴇʟᴇɢʀᴀᴍ ID: {Telegram ID}\nAᴅᴅᴇᴅ: {Added}\nSᴏᴜʀᴄᴇ: {Source}\nExᴘɪʀʏ: {Expiry}", ["Name","Username","Telegram ID","Added","Source","Expiry"]),
    "user_drafts": ("USER DRAFTS", "<tg-emoji emoji-id=\"5431721976769027887\">📂</tg-emoji> USER DRAFTS\n━━━━━━━━━━━━━━━━━━\n\nDʀᴀғᴛs: {Draft Count}", ["Draft Count"]),
    "user_remove_confirm": ("PERMANENT REMOVE", "<tg-emoji emoji-id=\"5445267414562389170\">🗑</tg-emoji> PERMANENT REMOVE\n━━━━━━━━━━━━━━━━━━\n\nRemove {Name} ({Telegram ID})? This permanently deletes access and saved drafts.", ["Name","Telegram ID"]),
    "user_added": ("USER ADDED", "<tg-emoji emoji-id=\"6127296324107769784\">✅</tg-emoji> USER ADDED\n\n{Name}\n{Username}\nID: {Telegram ID}\n\nBᴏᴛ ᴀᴄᴄᴇss ɪs ɴᴏᴡ ᴀᴄᴛɪᴠᴇ.", ["Name","Username","Telegram ID"]),
    "post_name_prompt": ("POST NAME", "<tg-emoji emoji-id=\"5395444784611480792\">✏️</tg-emoji> NAME\n\nCᴜʀʀᴇɴᴛ: {Post Name}\n\nSend the post name.", ["Post Name"]),
    "post_title_prompt": ("TITLE", "<tg-emoji emoji-id=\"5334882760735598374\">📝</tg-emoji> TITLE\n\nSend the post title.", []),
    "button_add_prompt": ("ADD BUTTON", "<tg-emoji emoji-id=\"5397916757333654639\">➕</tg-emoji> ADD BUTTON\n\nFormat: <code>Button Text | URL</code>. Premium emoji codes are optional.", []),
    "button_edit_prompt": ("EDIT BUTTON", "<tg-emoji emoji-id=\"5395444784611480792\">✏️</tg-emoji> EDIT BUTTON\n\nCᴜʀʀᴇɴᴛ: {Current Button}\n\nSend the new value.", ["Current Button"]),
    "destination_prompt": ("DESTINATION", "<tg-emoji emoji-id=\"5271604874419647061\">📍</tg-emoji> DESTINATION\n\n{Prompt}", ["Prompt"]),
    "users_state": ("USERS STATE", "{State Title}\n━━━━━━━━━━━━━━━━━━\n\nUѕᴇʀѕ: {User Count}{Empty State}", ["State Title","User Count","Empty State"]),
    "duration_prompt": ("ACCESS DURATION", "<tg-emoji emoji-id=\"5877613700344450910\">⏲</tg-emoji> {Label}\n\nSend a duration such as 7D, or 0D for unlimited access.", ["Label"]),
}


def _render_custom_entities_for_ui(text, entities=None, custom_emoji_id=None):
    raw=str(text or "")
    replacements=[]
    for e in entities or []:
        if not isinstance(e,dict) or e.get("type")!="custom_emoji" or not e.get("custom_emoji_id"): continue
        try:
            off=int(e.get("offset",0)); length=int(e.get("length",0))
            start=_utf16_to_py_index(raw,off); end=_utf16_to_py_index(raw,off+length)
            if 0<=start<end<=len(raw):
                replacements.append((start,end,str(e["custom_emoji_id"])))
        except Exception: continue
    for start,end,eid in sorted(replacements,reverse=True):
        fallback=raw[start:end] or "⭐️"
        raw=raw[:start]+f'<tg-emoji emoji-id="{eid}">{_html_escape(fallback)}</tg-emoji>'+raw[end:]
    if custom_emoji_id and not replacements:
        raw=f'<tg-emoji emoji-id="{str(custom_emoji_id)}">⭐️</tg-emoji> '+raw
    return raw

def _first_custom_emoji_id(entities):
    for e in entities or []:
        if isinstance(e, dict) and e.get("type") == "custom_emoji" and e.get("custom_emoji_id"):
            return str(e.get("custom_emoji_id"))
    return ""

def _ui_detail_value(value):
    """Render every {Value} as Telegram monospace/tap-to-copy.
    Premium Emoji entities inside values remain Premium Emoji, while all
    ordinary value text (including @usernames) is escaped safely.
    """
    import html
    raw = html.unescape(str(value or ""))
    tag_re = re.compile(
        r'<tg-emoji\b[^>]*?emoji-id="(\d+)"[^>]*>(.*?)</tg-emoji>',
        re.I | re.S,
    )
    out = []
    cursor = 0
    for match in tag_re.finditer(raw):
        if match.start() > cursor:
            out.append("<code>" + _html_escape(raw[cursor:match.start()]) + "</code>")
        emoji_id = match.group(1)
        fallback = _html_escape(match.group(2) or "•")
        out.append(f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>')
        cursor = match.end()
    if cursor < len(raw):
        out.append("<code>" + _html_escape(raw[cursor:]) + "</code>")
    return "".join(out) or "<code>—</code>"

def _placeholder_key(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())

_BOT_MENTION_CACHE = None


def _bot_mention():
    """Return the bot's own linked name, matching the Bot repository's pattern."""
    global _BOT_MENTION_CACHE
    if _BOT_MENTION_CACHE is not None:
        return _BOT_MENTION_CACHE
    import html
    response = tg("getMe", {})
    me = response.get("result") or {} if isinstance(response, dict) else {}
    username = str(me.get("username") or "").strip()
    first_name = str(me.get("first_name") or "").strip()
    last_name = str(me.get("last_name") or "").strip()
    bot_name = html.escape(" ".join(part for part in (first_name, last_name) if part) or "Bot", quote=True)
    _BOT_MENTION_CACHE = (
        f'<a href="https://t.me/{html.escape(username, quote=True)}">{bot_name}</a>'
        if username else bot_name
    )
    if response.get("ok") and me.get("id"):
        print(
            f"BOT IDENTITY: bot_id={me.get('id')} "
            f"username=@{username or 'unavailable'}",
            flush=True,
        )
    return _BOT_MENTION_CACHE


def _page_text(key, **details):
    item = PAGE_TEXT_DEFINITIONS.get(str(key))
    if not item:
        return ""
    values = {str(k): str(v) for k, v in details.items()}
    if str(key) == "admin_root":
        # This value is generated from Telegram getMe and safely HTML-escaped
        # inside _bot_mention; never accept caller-supplied markup here.
        values["bot_mention"] = _bot_mention()
    normalized = {_placeholder_key(k): v for k, v in values.items()}
    aliases = {"currentcolor": "currentcolour", "currentcolour": "currentcolor", "userid": "telegramid", "telegramuserid": "telegramid"}
    def replace_value(match):
        raw = str(match.group(1))
        if raw in values:
            value = values[raw]
        else:
            key_norm = _placeholder_key(raw)
            if key_norm in normalized:
                value = normalized[key_norm]
            else:
                alias = aliases.get(key_norm)
                value = normalized.get(alias, "—") if alias else "—"
        # The bot mention is generated internally from getMe and escaped by
        # _bot_mention; every other dynamic value remains escaped as plain text.
        if str(key) == "admin_root" and raw == "bot_mention":
            return value
        # Telegram <code> is monospace and tap-to-copy; escape the value so
        # user-supplied text can never become UI HTML.
        return _ui_detail_value(value)
    return _ensure_page_separator(re.sub(r"\{([^{}]+)\}", replace_value, str(item[1])))


def _html_escape(value):
    import html
    return html.escape(str(value), quote=False)


def _code(value):
    """Render a safely escaped value as Telegram HTML code text."""
    return f"<code>{_html_escape(value)}</code>"




# ---------------------------------------------------------------------------
# UI PRESENTATION RULE — PERMANENT:
# Main headings and button labels stay in normal font; all supporting UI copy uses
# the project's Small-Caps style. UI emoji glyphs are never sent as ordinary
# Unicode emoji: known UI glyphs are rendered through Telegram Premium custom
# emoji entities. Keep this presentation logic code-side to avoid unnecessary
# Supabase/Render load while preserving existing feature behavior.
# ---------------------------------------------------------------------------
FONTPOST_SMALL_CAPS = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz",
    "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)
FONTPOST_UI_EMOJI = {
    "⚡️":"5843553939672274145","❤️":"5449505950283078474","✨":"5472164874886846699",
    "🔥":"5420315771991497307","🚀":"5445284980978621387","🎯":"5350460637182993292",
    "🎉":"5436040291507247633","🏆":"5409008750893734809","💎":"5807465992363710697",
    "👑":"5807868868886009920","💯":"5188208446461188962","✅":"5920052658743283381",
    "❌":"5258226313285607065","❗️":"5274099962655816924","❓":"5436113877181941026",
    "💡":"5422439311196834318","🔔":"5458603043203327669","📣":"5469903029144657419",
    "📝":"5334882760735598374","✏️":"5395444784611480792","📂":"5431721976769027887",
    "📁":"5875206779196935950","🔍":"5874960879434338403","📊":"5231200819986047254",
    "📈":"5373001317042101552","📉":"5361748661640372834","💰":"5375296873982604963",
    "💸":"5472030678633684592","🎁":"5199749070830197566","🌟":"5458799228719472718",
    "⭐️":"5874948844935974490","🤝":"5357080225463149588","👍":"5469770542288478598",
    "👎":"5472309400536358507","👏":"5471921242866981303","🙏":"5472189549473963781",
    "😎":"5373141891321699086","🤩":"5373026167722876724","😂":"5370953476635368811",
    "❤️‍🔥":"5449394813709327952","💀":"5370971163310693562","👀":"5424885441100782420",
    "🎮":"5467583879948803288","📱":"5407025283456835913","💻":"5431376038628171216",
    "🌈":"5427042798878610107","🌍":"5399898266265475100","☕️":"5359370246190801956",
    "🍀":"5395325195542078574","🌸":"5440354006335495210","🌹":"5440911110838425969",
    "🎂":"5370999492914976897","🍕":"5370980663778351052","🍔":"5372998546788194447",
    "🍓":"5469963154391833732","🐶":"5283020991981693429","🐱":"5282816560128336499",
    "🦋":"5445096582238181549","🦄":"5415696465945173620","🐼":"5280639613004685879",
    "🦁":"5397972596203462916","🐯":"5364298326025970096","🐸":"5411083752673650595",
    "🐵":"5465449362807070392","☀️":"5469947168523558652","🌧":"5283243028905994049",
    "❄️":"5431895003821513760","🌩":"5282731554135615450","🚗":"5445085952194124000",
    "✈️":"5361600266225326825","🏠":"5465226866321268133","🏢":"5264733042710181045",
    "🏥":"5264827875588077689","🎵":"5188621441926438751","🎬":"5375464961822695044",
    "🎨":"5431456208487716895","🎤":"5382360961313152917","🎸":"5465665777619204788",
    "🏀":"5384088040677319401","⚽️":"5373101763442255191","🎓":"5375163339154399459",
    "📚":"5373098009640836781","💙":"5449759615346548186","🧠":"5237799019329105246",
    "🔐":"5472308992514464048","🔑":"5330115548900501467","👤":"5870994129244131212",
    "👥":"5886412370347036129","⚙️":"5929331428780151040","🚫":"5929331428780151040",
    "🔘":"6181690847961027504","⏱":"5382194935057372936","🖋":"5210683855702354045",
    "🗑":"5465665476971471368","🔄":"5375338737028841420","🔤":"6124975405385391463",
    "😀":"5897501460509234625","🆕":"5271769436091595473","📢":"5424818078833715060",
    "🔁":"5375338737028841420","📋":"5877301185639091664","🗨":"5271604874419647061",
}
def _fontpost_small_caps(value):
    return str(value or "").translate(FONTPOST_SMALL_CAPS)

def _fontpost_collapse_duplicate_emoji_tags(value):
    """Collapse accidental repeated wrappers of the same Premium Emoji."""
    text = str(value or "")
    pattern = re.compile(
        r'(<tg-emoji\b[^>]*emoji-id="(\d+)"[^>]*>)'
        r'\s*<tg-emoji\b[^>]*emoji-id="\2"[^>]*>(.*?)</tg-emoji>\s*</tg-emoji>',
        re.I | re.S,
    )
    previous = None
    while text != previous:
        previous = text
        text = pattern.sub(r"\1\3</tg-emoji>", text)
    return text

def _fontpost_small_caps_html_safe(value):
    text = str(value or "")
    tokens = []
    def stash(match):
        token = f"{chr(0)}{len(tokens)}{chr(0)}"
        tokens.append(match.group(0))
        return token
    # Telegram identifiers and explicit <code>/<pre> values are immutable
    # presentation: never run Small-Caps over their contents. Telegram renders
    # these as normal monospace and makes <code> values tap-to-copy.
    protected = re.sub(r"<(?:code|pre)\b[^>]*>.*?</(?:code|pre)>", stash, text, flags=re.I | re.S)
    # Template variables are literal placeholders, not prose. Keep their exact
    # spelling and typography unless the author explicitly styles them.
    protected = re.sub(r"\{[^{}]+\}", stash, protected)
    protected = re.sub(r"@[A-Za-z0-9_]{1,32}", stash, protected)
    protected = re.sub(r"<[^>]+>", stash, protected)
    protected = _fontpost_small_caps(protected)
    for i, tag in enumerate(tokens):
        protected = protected.replace(f"{chr(0)}{i}{chr(0)}", tag)
    return protected

def _fontpost_replace_unknown_emojis(value):
    """Guarantee Font-Post UI never emits a plain Unicode emoji."""
    text = str(value or "")
    tag_pattern = re.compile(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", re.I | re.S)
    tags = []
    def stash(match):
        token = f"{chr(0)}{len(tags)}{chr(0)}"
        tags.append(match.group(0))
        return token
    protected = tag_pattern.sub(stash, text)
    protected = re.sub(
        r"(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF])(?:\uFE0F|\u200D[\U0001F000-\U0001FAFF])*",
        lambda m: '<tg-emoji emoji-id="5897501460509234625">•</tg-emoji>',
        protected,
    )
    for i, tag in enumerate(tags):
        protected = protected.replace(f"{chr(0)}{i}{chr(0)}", tag)
    return protected

def _fontpost_render_ui_text(value):
    """Remove unsupported custom-emoji wrappers without corrupting text."""
    text = str(value or "")
    # Keep inner fallback text; headings sometimes store their first letter
    # inside a Premium Emoji tag.
    text = re.sub(r"<tg-emoji\b[^>]*>(.*?)</tg-emoji>", r"\1", text, flags=re.I | re.S)
    text = re.sub(r"&lt;/?tg-emoji\b[^&]*?&gt;", "", text, flags=re.I)
    text = re.sub(r"(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF]|[\uFE0F\u200D\u20E3])", "", text)
    return re.sub(r"[ \t]{2,}", " ", text)

def is_admin(uid):
    return int(uid or 0) in ADMIN_IDS


def _user_row(uid):
    if not supabase:
        return None
    try:
        rows = (
            supabase.table("bot_users")
            .select("telegram_id,username,first_name,last_name,is_root_admin,active,added_by,added_at,last_seen_at,updated_at,expires_at")
            .eq("telegram_id", int(uid))
            .limit(1)
            .execute()
            .data or []
        )
        return rows[0] if rows else None
    except Exception as exc:
        print(f"USER LOOKUP ERROR: {exc}", flush=True)
        return None


def _expiry_dt(value):
    if not value:
        return None
    try:
        raw=str(value).replace("Z","+00:00")
        dt=datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _effective_user_active(row,persist=True):
    if not row or row.get("is_root_admin") or not row.get("active"):
        return False
    expiry=_expiry_dt(row.get("expires_at"))
    if expiry and expiry <= datetime.now(timezone.utc):
        if persist and supabase:
            try:
                stamp=datetime.now(timezone.utc).isoformat()
                supabase.table("bot_users").update({"active":False,"updated_at":stamp}).eq("telegram_id",int(row["telegram_id"])).eq("is_root_admin",False).execute()
                row["active"]=False
            except Exception as exc:
                print(f"USER EXPIRY UPDATE ERROR: {exc}",flush=True)
        return False
    return True


def is_user_access(uid):
    return _effective_user_active(_user_row(uid))


def _public_mode():
    return bool(_setting("public_mode", False))

def _sync_public_mode_users(enabled):
    """Enable/disable only users created automatically by Public Mode."""
    if not supabase:
        return False
    try:
        now=datetime.now(timezone.utc).isoformat()
        if enabled:
            # Re-activate previous Public Mode users without touching users
            # that were manually added by an admin.
            supabase.table("bot_users").update({
                "active": True,
                "expires_at": None,
                "updated_at": now,
            }).eq("is_root_admin", False).eq("added_by", 0).execute()
        else:
            # Public Mode users are permanently marked by added_by=0.
            # Blocking preserves every user/draft/activity record.
            supabase.table("bot_users").update({
                "active": False,
                "updated_at": now,
            }).eq("is_root_admin", False).eq("added_by", 0).eq("active", True).execute()
        with CACHE_LOCK:
            ACCESS_CACHE.clear()
        return True
    except Exception as exc:
        print(f"PUBLIC MODE USER SYNC ERROR: {exc}", flush=True)
        return False

def _ensure_public_user(uid, msg=None):
    if not supabase or is_admin(uid):
        return True
    try:
        row=_user_row(uid)
        # Public-mode users are marked with added_by=0. They may be
        # reactivated when Public Mode is enabled again. Manually-added users
        # keep their own admin-controlled access state.
        if row and not row.get("active") and int(row.get("added_by") or 0) != 0:
            return False

        info=_telegram_user(msg or {}) if msg else {}
        stamp=datetime.now(timezone.utc).isoformat()

        if row:
            # Do not write to Supabase on every Public Mode message. Only
            # re-activate an auto-created user or fill missing profile fields.
            update={}
            if not row.get("active") and int(row.get("added_by") or 0) == 0:
                update["active"]=True
                update["expires_at"]=None
            if not str(row.get("username") or "").strip() and info.get("username"):
                update["username"]=info["username"]
            if not str(row.get("first_name") or "").strip() and info.get("first_name"):
                update["first_name"]=info["first_name"]
            if not str(row.get("last_name") or "").strip() and info.get("last_name"):
                update["last_name"]=info["last_name"]
            if update:
                update["updated_at"]=stamp
                supabase.table("bot_users").update(update).eq("telegram_id",int(uid)).eq("is_root_admin",False).execute()
                _invalidate_access(uid)
            return True

        # New Public Mode users are inserted once; subsequent messages are
        # read-only on the access path unless profile fields are incomplete.
        payload={
            "telegram_id":int(uid),
            "username":info.get("username"),
            "first_name":info.get("first_name"),
            "last_name":info.get("last_name"),
            "is_root_admin":False,
            "active":True,
            "expires_at":None,
            "added_by":0,
            "added_at":stamp,
            "updated_at":stamp,
        }
        supabase.table("bot_users").upsert(payload,on_conflict="telegram_id").execute()
        _invalidate_access(uid)
        return True
    except Exception as exc:
        print(f"PUBLIC USER UPSERT ERROR: {exc}",flush=True)
        return False

def has_access(uid):
    uid=int(uid or 0)
    if is_admin(uid):return True
    now=time.time()
    with CACHE_LOCK:
        cached=ACCESS_CACHE.get(uid)
        if cached and now-cached[0] < ACCESS_CACHE_TTL:
            allowed=bool(cached[1])
            expiry_ts=cached[2] if len(cached)>2 else None
            # An active user's cached decision must never outlive its explicit
            # expiry. Block/unblock operations still invalidate the cache
            # immediately; this check covers time-based expiry locally.
            if allowed and expiry_ts is not None and now >= expiry_ts:
                ACCESS_CACHE.pop(uid,None)
            else:
                return allowed

    row=_user_row(uid)
    allowed=_effective_user_active(row)
    expiry_ts=None
    if row:
        expiry=_expiry_dt(row.get("expires_at"))
        if expiry:
            expiry_ts=expiry.timestamp()
    with CACHE_LOCK:
        ACCESS_CACHE[uid]=(time.time(),allowed,expiry_ts)
    return allowed


def _invalidate_access(uid):
    with CACHE_LOCK:
        ACCESS_CACHE.pop(int(uid), None)


def _telegram_user(msg):
    u = msg.get("from") or {}
    return {
        "telegram_id": int(u.get("id") or 0),
        "username": str(u.get("username") or "") or None,
        "first_name": str(u.get("first_name") or "") or None,
        "last_name": str(u.get("last_name") or "") or None,
    }


def ensure_root_admins():
    if not supabase:
        return
    for uid in sorted(ADMIN_IDS):
        try:
            supabase.table("bot_users").upsert({
                "telegram_id": int(uid),
                "is_root_admin": True,
                "active": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="telegram_id").execute()
        except Exception as exc:
            print(f"ROOT ADMIN SYNC ERROR ({uid}): {exc}", flush=True)


def touch_user(uid, user_info=None):
    """Refresh profile metadata only when this user's stored profile is incomplete."""
    if not supabase or is_admin(uid):
        return
    uid = int(uid)
    info = dict(user_info or {})
    try:
        row = _user_row(uid)
        if not row or not row.get("active"):
            return
        missing_name = not str(row.get("first_name") or "").strip()
        missing_username = not str(row.get("username") or "").strip()
        if not (missing_name or missing_username):
            return
        update = {}
        if missing_name and info.get("first_name"):
            update["first_name"] = str(info["first_name"])
            if info.get("last_name") is not None:
                update["last_name"] = str(info.get("last_name") or "") or None
        if missing_username and info.get("username"):
            update["username"] = str(info["username"])
        if not update:
            return
        update["updated_at"] = datetime.now(timezone.utc).isoformat()
        supabase.table("bot_users").update(update).eq("telegram_id", uid).eq("active", True).execute()
        print(f"USER PROFILE FIRST-MESSAGE REFRESHED uid={uid}", flush=True)
    except Exception as exc:
        print(f"USER PROFILE REFRESH ERROR uid={uid}: {exc}", flush=True)

def log_activity(uid, action, details=None, actor_uid=None):
    # Activity history is intentionally disabled; notifications are sent directly and are not persisted.
    return None


def _user_stats(uid):
    stats = {"drafts": 0, "activity": 0}
    if not supabase:
        return stats
    try:
        d = supabase.table(DRAFT_TABLE).select("id", count="exact").eq("admin_id", int(uid)).execute()
        stats["drafts"] = int(d.count or 0)
    except Exception:
        pass
    return stats


def _parse_access_duration(value):
    raw=str(value or "").strip().upper()
    if not re.fullmatch(r"\d{1,6}D",raw):
        return None,"Invalid duration. Send it like 0D, 1D, 2D, 3D..."
    return int(raw[:-1]),None


def _format_user_datetime(value):
    dt=_expiry_dt(value)
    if not dt:return "No Limit" if value is None else "—"
    return dt.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%H-%M ~ %d/%b/%Y").upper()


def add_user_access(actor_uid,value,duration):
    raw=str(value or "").strip()
    if not re.fullmatch(r"\d{1,20}",raw):return False,"Send only the numeric Telegram User ID."
    uid=int(raw)
    if uid<=0:return False,"Invalid Telegram User ID."
    days,err=_parse_access_duration(duration)
    if err:return False,err
    if is_admin(uid):return False,"That account is already a Root Admin."
    try:
        existing=_user_row(uid) or {}
        now=datetime.now(timezone.utc)
        expiry=None if days==0 else now+__import__("datetime").timedelta(days=days)
        info={"telegram_id":uid,"username":existing.get("username"),"first_name":existing.get("first_name"),"last_name":existing.get("last_name"),"expires_at":expiry.isoformat() if expiry else None}
        payload={"telegram_id":uid,"username":existing.get("username"),"first_name":existing.get("first_name"),"last_name":existing.get("last_name"),"is_root_admin":False,"active":True,"added_by":int(actor_uid),"added_at":existing.get("added_at") or now.isoformat(),"expires_at":info["expires_at"],"updated_at":now.isoformat()}
        supabase.table("bot_users").upsert(payload,on_conflict="telegram_id").execute()
        _invalidate_access(uid)
        with CACHE_LOCK:TOUCH_CACHE.pop(uid,None)
        log_activity(uid,"access_added",{"added_by":int(actor_uid),"days":days,"expires_at":info["expires_at"]},actor_uid)
        return True,info
    except Exception as exc:
        print(f"ADD USER ERROR: {exc}",flush=True)
        return False,"User could not be added. Check Supabase configuration."


def update_user_access(actor_uid,uid,duration,mode="unblock"):
    uid=int(uid)
    days,err=_parse_access_duration(duration)
    if err:return False,err
    if is_admin(uid):return False,"Root Admin access cannot be changed here."
    row=_user_row(uid)
    if not row:return False,"User not found."
    try:
        now=datetime.now(timezone.utc)
        current=_expiry_dt(row.get("expires_at"))
        if mode=="extend" and days>0 and current and current>now:
            expiry=current+__import__("datetime").timedelta(days=days)
        elif days==0:
            expiry=None
        else:
            expiry=now+__import__("datetime").timedelta(days=days)
        supabase.table("bot_users").update({"active":True,"expires_at":expiry.isoformat() if expiry else None,"updated_at":now.isoformat()}).eq("telegram_id",uid).eq("is_root_admin",False).execute()
        _invalidate_access(uid)
        log_activity(uid,"user_"+mode,{"actor":int(actor_uid),"days":days,"expires_at":expiry.isoformat() if expiry else None},actor_uid)
        return True,expiry.isoformat() if expiry else None
    except Exception as exc:
        print(f"UPDATE USER ACCESS ERROR: {exc}",flush=True)
        return False,"User access could not be updated."


def block_user_access(actor_uid,uid):
    uid=int(uid)
    if is_admin(uid):return False,"Root Admin cannot be blocked."
    try:
        row=_user_row(uid)
        if not row:return False,"User not found."
        update = {"active": False, "updated_at": datetime.now(timezone.utc).isoformat()}
        # Public Mode users are tagged with added_by=0. Preserve a manual block
        # across future Public Mode toggles by recording the blocking admin.
        if int(row.get("added_by") or 0) == 0:
            update["added_by"] = int(actor_uid)
        supabase.table("bot_users").update(update).eq("telegram_id",uid).eq("is_root_admin",False).execute()
        _invalidate_access(uid)
        with CACHE_LOCK:TOUCH_CACHE.pop(uid,None)
        log_activity(uid,"user_blocked",{"actor":int(actor_uid)},actor_uid)
        return True,None
    except Exception as exc:
        print(f"BLOCK USER ERROR: {exc}",flush=True)
        return False,"User could not be blocked."



def _user_picker_keyboard():
    return {
        "keyboard": [[{
            "text": "Sᴇʟᴇᴄᴛ Usᴇʀ",
            "icon_custom_emoji_id": "5870994129244131212",
            "request_users": {
                "request_id": 9103,
                "user_is_bot": False,
                "max_quantity": 1,
                "request_name": True,
                "request_username": True,
                "request_photo": False,
            },
        }]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
        "selective": True,
    }


def _dismiss_native_reply_keyboard(chat_id):
    """Remove persistent Details/feature request keyboards immediately."""
    result = tg("sendMessage", {"chat_id": int(chat_id), "text": "\u2063", "reply_markup": {"remove_keyboard": True}})
    if result.get("ok"):
        helper_mid = int((result.get("result") or {}).get("message_id") or 0)
        if helper_mid:
            try:
                tg("deleteMessage", {"chat_id": int(chat_id), "message_id": helper_mid})
            except Exception:
                pass


def _finish_details_workflow(uid, chat_id):
    _clear_session(uid)
    _dismiss_native_reply_keyboard(chat_id)


def _details_keyboard():
    return {"keyboard": [[{"text": "👤 User", "request_users": {"request_id": 78101, "user_is_bot": False, "max_quantity": 1, "request_name": True, "request_username": True}}, {"text": "🤖 Bot", "request_users": {"request_id": 78102, "user_is_bot": True, "max_quantity": 1, "request_name": True, "request_username": True}}], [{"text": "📢 Channel", "request_chat": {"request_id": 78103, "chat_is_channel": True, "request_title": True, "request_username": True}}, {"text": "👥 Group", "request_chat": {"request_id": 78104, "chat_is_channel": False, "request_title": True, "request_username": True}}], [{"text": "🏠 My Channel", "request_chat": {"request_id": 78105, "chat_is_channel": True, "chat_is_created": True, "request_title": True, "request_username": True}}, {"text": "🏠 My Group", "request_chat": {"request_id": 78106, "chat_is_channel": False, "chat_is_created": True, "request_title": True, "request_username": True}}]], "resize_keyboard": True, "is_persistent": True}

def _details_copy_markup(value):
    return {"inline_keyboard": [[{"text": "Copy " + str(value), "copy_text": {"text": str(value)}}]]}

def _send_details_user(chat_id, user):
    user = dict(user or {})
    uid = user.get("user_id") or user.get("id")
    name = " ".join(str(v) for v in (user.get("first_name"), user.get("last_name")) if v).strip()
    if not uid or not name:
        return send(chat_id, "Telegram did not provide complete details for this shared user.")
    username = str(user.get("username") or "").strip().lstrip("@")
    heading = "🤖 Bot" if user.get("is_bot") else "👤 User"
    lines = ["<b>" + heading + "</b>", "", "🆔 <b>ID:</b> <code>" + _html_escape(uid) + "</code>"]
    if username: lines.append("🔗 <b>Username:</b> @" + _html_escape(username))
    lines.append("📝 <b>Name:</b> " + _html_escape(name))
    return tg("sendMessage", {"chat_id": chat_id, "text": chr(10).join(lines), "parse_mode": "HTML", "reply_markup": _details_copy_markup(uid)})

def _send_details_chat(chat_id, shared, kind):
    target = (shared or {}).get("chat_id")
    if not target: return send(chat_id, "Telegram did not provide a chat ID.")
    result = tg("getChat", {"chat_id": target})
    info = (result.get("result") or {}) if result.get("ok") else {}
    title = str(info.get("title") or (shared or {}).get("title") or "").strip()
    username = str(info.get("username") or (shared or {}).get("username") or "").strip().lstrip("@")
    if not title: return send(chat_id, "The exact chat title could not be retrieved. Add the bot to that chat and try again.")
    heading = "📢 <b>Channel</b>" if kind == "channel" else "👥 <b>Group</b>"
    lines = [heading, "", "🆔 <b>ID:</b> <code>" + _html_escape(target) + "</code>"]
    if username: lines.append("🔗 <b>Username:</b> @" + _html_escape(username))
    lines.append("📝 <b>Title:</b> " + _html_escape(title))
    return tg("sendMessage", {"chat_id": chat_id, "text": chr(10).join(lines), "parse_mode": "HTML", "reply_markup": _details_copy_markup(target)})
def _send_user_details(chat_id, payload, source=""):
    payload = dict(payload or {})
    uid = payload.get("id") or payload.get("user_id") or "—"
    first = payload.get("first_name") or ""
    last = payload.get("last_name") or ""
    name = " ".join(x for x in [first, last] if x).strip() or "—"
    username = payload.get("username")
    username = "@" + str(username).lstrip("@") if username else "—"
    lines = [
        '<tg-emoji emoji-id="5879770735999717115">👤</tg-emoji> Uѕᴇʀ Dᴇᴛᴀɪʟs',
        "",
        f"Nᴀᴍᴇ: {_code(name)}",
        f"Usᴇʀɴᴀᴍᴇ: {_code(username)}",
        f"Tᴇʟᴇɢʀᴀᴍ ID: {_code(uid)}",
    ]
    if payload.get("is_bot") is not None:
        lines.append(f"Bᴏᴛ: {'Yᴇs' if payload.get('is_bot') else 'Nᴏ'}")
    send(chat_id, "\n".join(lines))

def remove_user_access(actor_uid, uid):
    uid = int(uid)
    if is_admin(uid):
        return False, "Root Admin cannot be removed from Users."
    try:
        # Drafts are shared across bot instances; removing access in one bot
        # must never delete shared drafts used by the other bot.
        supabase.table("bot_users").delete().eq("telegram_id", uid).eq("is_root_admin", False).execute()
        _invalidate_access(uid)
        with CACHE_LOCK:
            TOUCH_CACHE.pop(uid, None)
        _clear_session(uid)
        _forget_panel(uid)
        return True, None
    except Exception as exc:
        print(f"REMOVE USER ERROR: {exc}", flush=True)
        return False, "Permanent deletion failed."


def users_menu(chat_id,mid=None):
    public=_public_mode()
    state="ON" if public else "OFF"
    rows=[[btn("➕ Add User","users_add")],[btn("🟢 Active Users","users_active")],[btn("🔴 Blocked Users","users_blocked")],[btn(f"Public • {state}","public_toggle")],[btn("Back","root")]]
    text=_page_text("users_menu")
    return edit(chat_id,mid,text,rows) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0,chat_id,text,rows)

def users_add_menu(chat_id,mid=None):
    rows=[[btn("🆔 Add by Telegram ID","users_add_id")],[btn("Back","users")]]
    text=_page_text("users_add_menu")
    return edit(chat_id,mid,text,rows) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0,chat_id,text,rows)

def _sync_expired_users():
    if not supabase:
        return
    try:
        now = datetime.now(timezone.utc).isoformat()
        supabase.table("bot_users").update({"active": False, "updated_at": now}).eq("is_root_admin", False).eq("active", True).not_.is_("expires_at", "null").lte("expires_at", now).execute()
    except Exception as exc:
        print(f"EXPIRED USERS SYNC ERROR: {exc}", flush=True)

def users_state_menu(chat_id, mid=None, active=True):
    if not supabase:
        return edit(chat_id, mid, "❌ MongoDB Atlas is not configured.", [[btn("Back", "users")]])
    _sync_expired_users()
    try:
        rows = supabase.table("bot_users").select("telegram_id,username,first_name,last_name,active,expires_at").eq("is_root_admin", False).eq("active", bool(active)).order("added_at", desc=True).limit(100).execute().data or []
    except Exception as exc:
        print(f"USER STATE LIST ERROR: {exc}", flush=True)
        rows = []
    title = "ACTIVE USERS" if active else "BLOCKED USERS"
    icon_id = "5427009714745517609" if active else "5465665476971471368"
    lines = [f'<tg-emoji emoji-id="{icon_id}">{"✅" if active else "🗑"}</tg-emoji> {title}', "━━━━━━━━━━━━━━━━━━", "", f'Uѕᴇʀѕ: {len(rows)}']
    buttons = []
    for user in rows:
        uid = int(user.get("telegram_id") or 0)
        name = " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x).strip()
        username = f"@{user.get('username')}" if user.get("username") else ""
        label = name or username or str(uid)
        buttons.append([btn(f"👤 {label[:42]}", f"user_open:{uid}")])
    if not rows:
        lines.append("\nNᴏ ᴜsᴇʀs ɪɴ ᴛʜɪs sᴛᴀᴛᴇ.")
    buttons.append([btn("Back", "users")])
    return edit(chat_id, mid, "\n".join(lines), buttons) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0,chat_id,"\n".join(lines),buttons)



DEFAULT_EMOJI_PACK_SLUG = "RestrictedEmoji"

BUILTIN_EMOJI_PACKS = {
    DEFAULT_EMOJI_PACK_SLUG: {
        "title": "Animated Emoji @lexxiowner",
        "emojis": [],
        "builtin": True,
    },
}
def _user_emoji_packs():
    # Retired feature: never load legacy emoji-pack settings.
    return {}

def _emoji_packs():
    # Emoji-pack importing/browsing has been retired. Legacy database values
    # are purged during startup and are never loaded into runtime state.
    return {}

def _available_button_emojis():
    now = time.time()
    with CACHE_LOCK:
        cached = EMOJI_LOOKUP_CACHE.get("button_choices")
        if cached and now - cached[0] < EMOJI_LOOKUP_CACHE_TTL:
            return list(cached[1])
    choices=[]; seen=set()
    for pack in _emoji_packs().values():
        for item in (pack or {}).get("emojis") or []:
            if not isinstance(item,dict): continue
            emoji_id=str(item.get("custom_emoji_id") or "")
            if not emoji_id.isdigit() or emoji_id in seen: continue
            seen.add(emoji_id)
            choices.append((emoji_id,str(item.get("emoji") or "✨")))
    with CACHE_LOCK:
        EMOJI_LOOKUP_CACHE["button_choices"]=(time.time(),list(choices))
    return choices

def _emoji_pack_callback_key(slug):
    # Telegram callback_data is limited to 64 bytes. Sticker-set names can
    # themselves be long, so never put the raw slug into callback_data.
    import hashlib
    return hashlib.sha1(str(slug).encode("utf-8")).hexdigest()[:12]


def _emoji_pack_from_callback_key(packs, key):
    key = str(key or "")
    for slug, pack in (packs or {}).items():
        if _emoji_pack_callback_key(slug) == key:
            return slug, pack
    return "", None


def _emoji_pack_slug(value):
    raw = str(value or "").strip()
    # Accept the normal Telegram addemoji URL in http/https form, with or
    # without a trailing slash/query, plus a plain pack name.
    m = re.search(r"(?:https?://)?(?:t\.me|telegram\.me)/addemoji/([A-Za-z0-9_]+)", raw, re.I)
    if m:
        return m.group(1)
    m = re.search(r"^tg://addemoji\?set=([A-Za-z0-9_]+)$", raw, re.I)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_]{1,64}", raw):
        return raw
    return ""



EMOJI_PACK_INSTRUCTIONS = (
    "Iᴍᴘᴏʀᴛᴇᴅ ᴄᴜsᴛᴏᴍ Eᴍᴏᴊɪs ᴀʀᴇ ᴀᴠᴀɪʟᴀʙʟᴇ ғᴏʀ Pᴏsᴛ Tɪᴛʟᴇs, Bᴜᴛᴛᴏɴ Iᴄᴏɴs."
)
EMOJI_OWNER_LINE = "Nᴇᴡ Cᴜsᴛᴏᴍ Pʀᴇᴍɪᴜᴍ Eᴍᴏᴊɪs Kᴇ Lɪʏᴇ Cᴏɴᴛᴀᴄᴛ Kᴀʀᴇɴ: @lexxiowner"

def emoji_pack_detail(chat_id, mid, slug, pack, page=1):
    items = [item for item in (pack.get("emojis") or []) if isinstance(item, dict) and item.get("custom_emoji_id")]
    # Telegram reply_markup has a size limit. With a Premium custom-emoji icon
    # plus CopyTextButton on each item, 90 is the safe maximum for current IDs.
    # It remains within the requested "up to 100" range without losing either
    # the Premium visual or direct  clipboard copy.
    per_page = 95
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    visible = items[start:start + per_page]

    callback_key = _emoji_pack_callback_key(slug)
    rows = []
    row = []
    for item in visible:
        emoji_id = str(item.get("custom_emoji_id"))
        # Premium Emoji is the only visible glyph; CopyTextButton copies {ID}.
        row.append(btn("⠀", copy_text="{"+emoji_id+"}", emoji_key=emoji_id))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav = []
    if page > 1:
        nav.append(btn("Previous", f"emoji_pack:{callback_key}:{page - 1}"))
    if page < total_pages:
        nav.append(btn("Next", f"emoji_pack:{callback_key}:{page + 1}"))
    if nav:
        rows.append(nav)
    if page == total_pages and is_admin(chat_id) and slug not in BUILTIN_EMOJI_PACKS:
        rows.append([btn("🗑 Remove Pack", f"emoji_pack_remove:{callback_key}:{page}")])
    rows.append([btn("Back", "emoji_packs")])

    text = (
        _emoji_pack_display_html(pack, slug)
        + "\n━━━━━━━━━━━━━━━━━━\n\n"        + f"Tᴏᴛᴀʟ Eᴍᴏᴊɪs: {len(items)}"
        + f"\nPᴀɢᴇ: {page}/{total_pages}"
        + "\n\n"
        + EMOJI_PACK_INSTRUCTIONS
        + "\n\n" + EMOJI_OWNER_LINE
    )
    return edit(chat_id, mid, text, rows)


def _clean_emoji_pack_title(value, slug=""):
    raw = str(value or slug or "").strip()
    # Remove every Telegram-style username, then append exactly one owner
    # username to every displayed/imported pack name.
    raw = re.sub(r"@[A-Za-z0-9_]{1,32}", "", raw)
    raw = re.sub(r"\s{2,}", " ", raw).strip(" -_•|:")
    base = raw or str(slug or "Emoji Pack")
    return f"{base} @lexxiowner"

def _emoji_pack_display_name(pack, slug):
    clean = _clean_emoji_pack_title((pack or {}).get("title"), slug)
    return clean


def _emoji_pack_display_html(pack, slug):
    """First Premium Emoji + clean pack title + fixed owner suffix for messages."""
    items = (pack or {}).get("emojis") or []
    first = items[0] if items and isinstance(items[0], dict) else {}
    emoji_id = str(first.get("custom_emoji_id") or "")
    fallback = str(first.get("emoji") or "✨")
    name = _emoji_pack_display_name(pack, slug)
    if emoji_id.isdigit():
        return f'<tg-emoji emoji-id="{emoji_id}">{_html_escape(fallback)}</tg-emoji> {_html_escape(name)}'
    return f'{_html_escape(fallback)} {_html_escape(name)}'

def _normalize_emoji_pack_records(packs):
    normalized = {}
    changed = False
    for slug, pack in (packs or {}).items():
        if not isinstance(pack, dict):
            continue
        item = dict(pack)
        clean = _clean_emoji_pack_title(item.get("title"), slug)
        if item.get("title") != clean:
            item["title"] = clean
            changed = True
        normalized[str(slug)] = item
    return normalized, changed


def emoji_packs_menu(chat_id, mid=None):
    text="<b><u>EMOJI FEATURES REMOVED</u></b>\n\n<i>Emoji packs and emoji picker controls are no longer available.</i>"
    rows=[[btn("Back","root")]]
    return edit(chat_id,mid,text,rows) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0,chat_id,text,rows)

BUTTON_EMOJI_DEFAULTS = {
    "font": "6124975405385391463",
    "post": "5877700484453634587",
    "root": "5244628717409439861",
    "users": "5886412370347036129",
    "post_new": "5271769436091595473",
    "post_drafts": "5873094527165665327",
    "users_add": "5258362837411045098",
    "users_list": "5886412370347036129",
    "users_add_id": "5301096984617166561",
    "emoji_packs": "5242267700872386174",
    "emoji_pack_add": "6156854417887859761",
    "nonuser_message": "5929331428780151040",
    "users_active": "5244483757968231937",
    "users_blocked": "5242266713029904594",
}

def _nonuser_message_payload():
    raw=_setting("non_user_message", DEFAULT_NON_USER_MESSAGE)
    if isinstance(raw,dict): return str(raw.get("text") or ""), _entity_payload(raw.get("entities") or [])
    return str(raw or DEFAULT_NON_USER_MESSAGE),[]

def _save_nonuser_message(uid, value, entities=None):
    value=str(value or "")
    if not value.strip(): return False,"Message cannot be empty."
    if len(value)>4096: return False,"Message is too long. Maximum 4096 characters."
    if not _save_setting("non_user_message",{"text":value,"entities":_entity_payload(entities or [])},uid): return False,"Could not save the message."
    return True,None

def _send_nonuser_message(chat_id):
    text,entities=_nonuser_message_payload()
    if not text:return {"ok":True}
    payload={"chat_id":chat_id,"text":text}
    if entities:
        payload["entities"]=entities
    elif re.search(r'<tg-emoji\b[^>]*emoji-id="\d+"[^>]*>.*?</tg-emoji>', text, re.I | re.S):
        # The built-in/default message may contain Telegram HTML custom-emoji
        # tags. Parse them as HTML so the tag itself can never leak to users.
        payload["parse_mode"]="HTML"
    return tg("sendMessage",payload)



def users_list_menu(chat_id,mid=None):
    if not supabase:return edit(chat_id,mid,"❌ Supabase is not configured.",[[btn("Back","users")]])
    try: rows=supabase.table("bot_users").select("telegram_id,username,first_name,last_name,active,is_root_admin").eq("is_root_admin",False).order("added_at",desc=True).limit(50).execute().data or []
    except Exception as exc: print(f"USER LIST ERROR: {exc}",flush=True); rows=[]
    buttons=[]
    for u in rows:
        name=" ".join(x for x in [u.get("first_name"),u.get("last_name")] if x) or ("@"+u["username"] if u.get("username") else str(u["telegram_id"]))
        buttons.append([btn(f"{name[:34]}",f"user_open:{int(u['telegram_id'])}",emoji_key=("5427009714745517609" if u.get("active") else "5465665476971471368"))])
    buttons.append([btn("Back","users")])
    text=_page_text("users_list",**{"User Count":len(rows)})
    if not rows:text+="\n\nNo users added yet."
    return edit(chat_id,mid,text,buttons)

def _source_name_for_user(row):
    source_id=int(row.get("added_by") or 0)
    if source_id==0:
        return "Public"
    try:
        data=tg("getChat",{"chat_id":source_id})
        chat=data.get("result") or {}
        name=" ".join(x for x in [chat.get("first_name"),chat.get("last_name")] if x).strip()
        if name:
            return name
        if chat.get("username"):
            return "@"+str(chat["username"])
    except Exception as exc:
        print(f"USER SOURCE LOOKUP ERROR: {exc}",flush=True)
    return str(source_id)

def user_details_menu(chat_id,mid,uid):
    row=_user_row(uid)
    if not row or row.get("is_root_admin"): return users_list_menu(chat_id,mid)
    # If old records are missing Telegram profile data, fetch the current
    # profile before rendering this page so the details appear immediately.
    if not row.get("username") or not row.get("first_name"):
        try:
            fresh=tg("getChat", {"chat_id": int(uid)})
            chat=fresh.get("result") or {}
            update={}
            if chat.get("username"):
                update["username"]=str(chat["username"])
            if chat.get("first_name"):
                update["first_name"]=str(chat["first_name"])
            if chat.get("last_name") is not None:
                update["last_name"]=str(chat.get("last_name") or "") or None
            if update:
                update["updated_at"]=datetime.now(timezone.utc).isoformat()
                supabase.table("bot_users").update(update).eq("telegram_id",int(uid)).execute()
                row=_user_row(uid) or row
        except Exception as exc:
            print(f"USER DETAIL REFRESH ERROR uid={uid}: {exc}", flush=True)
    stats=_user_stats(uid)
    name=" ".join(x for x in [row.get("first_name"),row.get("last_name")] if x) or "Unknown"
    active=bool(row.get("active"))
    status="ACTIVE" if active else "BLOCKED"
    added=_format_user_datetime(row.get("added_at"))
    source=_source_name_for_user(row)
    expiry=_format_user_datetime(row.get("expires_at"))
    text=_page_text("user_details",**{"Name":name,"Username":"@"+str(row["username"]) if row.get("username") else "—","Telegram ID":row["telegram_id"],"Added":added,"Source":source,"Expiry":expiry})
    rows=[[btn("Drafts",f"user_drafts:{uid}")]]
    if active: rows.append([btn("Block",f"user_block_confirm:{uid}",style="danger")])
    else: rows.append([btn("Unblock",f"user_unblock:{uid}")])
    rows.append([btn("Permanently Remove",f"user_remove_confirm:{uid}",style="danger")])
    rows.append([btn("Back","users")])
    return edit(chat_id,mid,text,rows)

def user_activity_menu(chat_id,mid,uid):
    if not _user_row(uid):return users_list_menu(chat_id,mid)
    return edit(chat_id,mid,"Activity history is disabled. Notifications are sent when needed and are not stored as an activity log.",[[btn("Back",f"user_open:{uid}")]])

def user_drafts_menu(chat_id,mid,uid):
    if not _user_row(uid):return users_list_menu(chat_id,mid)
    try:rows=supabase.table(DRAFT_TABLE).select("id,data,created_at,updated_at").eq("admin_id",int(uid)).order("updated_at",desc=True).limit(30).execute().data or []
    except Exception as exc:print(f"USER DRAFT LIST ERROR: {exc}",flush=True);rows=[]
    lines=[_page_text("user_drafts",**{"Draft Count":len(rows)}),""]
    for r in rows:
        d=r.get("data") or {}
        lines.append(f"• {_code(r.get('updated_at') or r.get('created_at') or '—')} — {_code(str(d.get('name') or 'Unnamed Post')[:80])} — {_code(r.get('id'))}")
    if not rows:lines.append("No drafts.")
    return edit(chat_id,mid,"\n".join(lines)[:3900],[[btn("Back",f"user_open:{uid}")]])

def _duration_prompt(chat_id, mid, target_uid, mode, back):
    """Prompt an admin for the access duration used by unblock/extend flows."""
    uid = _panel_uid_for_chat(chat_id) or int(chat_id)
    mode = str(mode or "").lower()
    if mode not in {"unblock", "extend"}:
        return edit(chat_id, mid, "Invalid access action.", [[btn("Back", "users")]])
    label = "Unblock user" if mode == "unblock" else "Extend access"
    _prompt(uid, "users", mode, mid=mid, target_uid=int(target_uid), back=str(back or "users"))
    return edit(
        chat_id, mid,
        _page_text("duration_prompt", **{"Label": label}),
        [[btn("Back", str(back or "users"))]],
    )


def user_remove_confirm(chat_id,mid,uid):
    row=_user_row(uid)
    if not row or row.get("is_root_admin"):return users_list_menu(chat_id,mid)
    name=" ".join(x for x in [row.get("first_name"),row.get("last_name")] if x) or str(uid)
    text=_page_text("user_remove_confirm",**{"Name":name,"Telegram ID":uid})
    rows=[[btn("🗑 YES, PERMANENTLY REMOVE",f"user_remove:{uid}")],[btn("⬅️ Cancel",f"user_open:{uid}")]]
    return edit(chat_id,mid,text,rows)

# Complete mathematical-alphabet tables used by the 25-style font engine.
def _math_table(upper, lower):
    src = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    dst = "".join(chr(upper + i) for i in range(26)) + "".join(chr(lower + i) for i in range(26))
    return str.maketrans(src, dst)


BOLD = _math_table(0x1D400, 0x1D41A)
ITALIC = _math_table(0x1D434, 0x1D44E)
SANS = _math_table(0x1D5A0, 0x1D5BA)
DOUBLE = _math_table(0x1D538, 0x1D552)
MONO = _math_table(0x1D670, 0x1D68A)
SCRIPT = _math_table(0x1D49C, 0x1D4B6)
BOLD_SCRIPT = _math_table(0x1D4D0, 0x1D4EA)
FRAKTUR = _math_table(0x1D504, 0x1D51E)
BOLD_FRAKTUR = _math_table(0x1D56C, 0x1D586)
SANS_BOLD = _math_table(0x1D5D4, 0x1D5EE)
SANS_ITALIC = _math_table(0x1D608, 0x1D622)
SANS_BOLD_ITALIC = _math_table(0x1D63C, 0x1D656)


def _patch(table, pairs):
    d = dict(table)
    for a, b in pairs.items():
        d[ord(a)] = b
    return d


BOLD = _patch(BOLD, {"h": "𝐡"})
ITALIC = _patch(ITALIC, {"h": "𝒉"})
DOUBLE = _patch(DOUBLE, {"C":"ℂ","H":"ℍ","N":"ℕ","P":"ℙ","Q":"ℚ","R":"ℝ","Z":"ℤ","c":"ℂ","h":"ℍ","n":"ℕ","p":"ℙ","q":"ℚ","r":"ℝ","z":"ℤ"})
SCRIPT = _patch(SCRIPT, {"B":"ℬ","E":"ℰ","F":"ℱ","H":"ℋ","I":"ℐ","L":"ℒ","M":"ℳ","R":"ℛ","e":"ℯ","g":"ℊ","o":"ℴ","c":"𝒸","d":"𝒹","f":"𝒻","h":"𝒽","i":"𝒾","l":"𝓁","m":"𝓂","n":"𝓃","p":"𝓅","q":"𝓆","r":"𝓇","s":"𝓈","t":"𝓉","u":"𝓊","v":"𝓋","w":"𝓌","x":"𝓍","y":"𝓎","z":"𝓏"})
FRAKTUR = _patch(FRAKTUR, {"C":"ℭ","H":"ℌ","I":"ℑ","R":"ℜ","Z":"ℨ"})

SMALL = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ")
SUPER = str.maketrans("0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ")
SUB = str.maketrans("0123456789+-=()aeoxhkn", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₙ")
FULL = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ０１２３４５６７８９")

IPA = str.maketrans({
    **{c:v for c,v in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "ɑɓɔɗɛɸɡɦɪʝƙʟɱɴɵƥʠɹsʈʉʋʍχʏʐ")},
    **{c:v for c,v in zip("abcdefghijklmnopqrstuvwxyz", "ɑɓɔɗɛɸɡɦɪʝƙʟɱɴɵƥʠɹsʈʉʋʍχʏʐ")},
})

FONT_STYLES = [
    ("26", "𝗕𝗼𝗹𝗱 — Bold"),
    ("1", "𝐇𝐞𝐥𝐥𝐨 — Serif Bold"), ("2", "𝐻𝑒𝑙𝑙𝑜 — Serif Italic"), ("3", "𝖧𝖾𝗅𝗅𝗈 — Sans"),
    ("4", "ℍ𝕖𝕝𝕝𝕠 — Double-Struck"), ("5", "ʜᴇʟʟᴏ — Small Caps"), ("6", "ᴴᵉˡˡᵒ — Superscript"),
    ("7", "ₕₑₗₗₒ — Subscript"), ("8", "『Hello』 — Double Bracket"), ("9", "【Hello】 — Black Bracket"),
    ("10", "〈Hello〉 — Angle Bracket"), ("11", "·Hello· — Dot Enclosed"), ("12", "»Hello« — Arrow Enclosed"),
    ("13", "◆Hello◆ — Diamond Enclosed"), ("14", "ɦɛʟʟɵ — IPA / Phonetic"), ("15", "𝔥𝔢𝔩𝔩𝔬 — Blackletter / Gothic"),
    ("16", "≡Hello≡ — Triple Mark"), ("17", "⌬Hello⌬ — Hex Mark"), ("18", "𝙷𝚎𝚕𝚕𝚘 — Monospace"),
    ("19", "𝓗𝓮𝓵𝓵𝓸 — Script"), ("20", "𝓗𝓮𝓵𝓵𝓸 — Bold Script"), ("21", "𝕳𝖊𝖑𝖑𝖔 — Bold Fraktur"),
    ("22", "𝗛𝗲𝗹𝗹𝗼 — Sans Bold"), ("23", "𝘏𝘦𝘭𝘭𝘰 — Sans Italic"), ("24", "𝙃𝙚𝙡𝙡𝙤 — Sans Bold Italic"),
    ("25", "Ｈｅｌｌｏ — Fullwidth"),
]
FONT_TABLES = {"1":BOLD,"2":ITALIC,"3":SANS,"4":DOUBLE,"5":SMALL,"6":SUPER,"7":SUB,"14":IPA,"15":FRAKTUR,"18":MONO,"19":SCRIPT,"20":BOLD_SCRIPT,"21":BOLD_FRAKTUR,"22":SANS_BOLD,"23":SANS_ITALIC,"24":SANS_BOLD_ITALIC,"25":FULL}
# The extra first-page Bold style is bold + underline, distinct from existing styles.
FONT_TABLES["26"] = {ord(ch): ch.translate(BOLD) + "\u0332" for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"}
WRAPPERS = {"8":("『","』"),"9":("【","】"),"10":("〈","〉"),"11":("·","·"),"12":("»","«"),"13":("◆","◆"),"16":("≡","≡"),"17":("⌬","⌬")}


def _utf16_len(value):
    return len(str(value).encode("utf-16-le")) // 2


def _utf16_to_py_index(value, offset):
    value = str(value)
    units = 0
    for i, ch in enumerate(value):
        next_units = units + (2 if ord(ch) > 0xFFFF else 1)
        if next_units > int(offset):
            return i
        units = next_units
    return len(value)


def font_convert(text, style_id):
    text = str(text or "")
    sid = str(style_id)
    if sid in WRAPPERS:
        a,b = WRAPPERS[sid]
        return f"{a}{text}{b}"
    table = FONT_TABLES.get(sid)
    if not table:
        return text
    # Preserve runtime-like braces exactly.
    return re.sub(r"\{.*?\}|[^{}]+", lambda m: m.group(0) if m.group(0).startswith("{") else m.group(0).translate(table), text)




def font_convert_with_custom_emojis(text, style_id, entities):
    """Convert text while preserving custom-emoji entities and wrapper semantics."""
    source = str(text or "")
    sid = str(style_id)
    custom = []
    for entity in entities or []:
        if not isinstance(entity, dict) or entity.get("type") != "custom_emoji":
            continue
        try:
            off = int(entity.get("offset", 0))
            length = int(entity.get("length", 0))
        except Exception:
            continue
        if off >= 0 and length > 0 and off + length <= _utf16_len(source):
            custom.append((off, length, dict(entity)))
    custom.sort(key=lambda x: x[0])

    # Ignore malformed/overlapping custom emoji entities rather than corrupting text.
    safe = []
    end = -1
    for off, length, entity in custom:
        if off < end:
            continue
        safe.append((off, length, entity))
        end = off + length

    if not safe:
        return font_convert(source, sid), []

    # Wrapper styles must wrap the COMPLETE converted string exactly once.
    # Previously each ordinary segment around a Premium Emoji received its own
    # pair of wrappers, producing output such as 『Hello』😀『World』 instead of
    # 『Hello 😀 World』.
    wrapper = WRAPPERS.get(sid)
    prefix, suffix = wrapper if wrapper else ("", "")

    parts = []
    rebuilt_entities = []
    cursor_units = 0
    out_units = _utf16_len(prefix)

    def append_plain(segment):
        nonlocal out_units
        if not segment:
            return
        table_style = sid if sid not in WRAPPERS else None
        converted = (
            font_convert(segment, table_style)
            if table_style
            else segment
        )
        parts.append(converted)
        out_units += _utf16_len(converted)

    for off, length, entity in safe:
        start = _utf16_to_py_index(source, off)
        finish = _utf16_to_py_index(source, off + length)
        before = source[_utf16_to_py_index(source, cursor_units):start]
        append_plain(before)
        emoji_text = source[start:finish]
        parts.append(emoji_text)
        rebuilt = dict(entity)
        rebuilt["offset"] = out_units
        rebuilt["length"] = _utf16_len(emoji_text)
        rebuilt_entities.append(rebuilt)
        out_units += _utf16_len(emoji_text)
        cursor_units = off + length

    tail = source[_utf16_to_py_index(source, cursor_units):]
    append_plain(tail)

    converted = prefix + "".join(parts) + suffix
    return converted, rebuilt_entities


# ---------------------------------------------------------------------------
# Persistent B2 drafts
# ---------------------------------------------------------------------------
DRAFT_LOCK = threading.RLock()
DRAFT_TABLE = "drafts"
# Owner Telegram accounts stay distinct for authentication, while their
# persistent Post Builder data is stored under one stable logical identity.
BOT_WIDE_OWNER_ID = 0
_SHARED_OWNER_MIGRATION_LOCK = threading.RLock()
_SHARED_OWNER_MIGRATED_TABLES = set()


def _owner_data_scope_ids(uid):
    if is_admin(uid):
        return [BOT_WIDE_OWNER_ID, *sorted(OWNER_IDS)]
    return [int(uid)]


def _owner_data_cache_key(pid, uid):
    owner_key = BOT_WIDE_OWNER_ID if is_admin(uid) else int(uid)
    return (owner_key, str(pid))


def _ensure_shared_owner_table(table):
    """Merge legacy records belonging to configured owners, not regular users."""
    if not supabase or not OWNER_IDS:
        return False
    table = str(table or "")
    if not table:
        return False
    if table in _SHARED_OWNER_MIGRATED_TABLES:
        return True
    with _SHARED_OWNER_MIGRATION_LOCK:
        if table in _SHARED_OWNER_MIGRATED_TABLES:
            return True
        try:
            result = (
                supabase.table(table)
                .update({"admin_id": BOT_WIDE_OWNER_ID})
                .in_("admin_id", sorted(OWNER_IDS))
                .execute()
            )
            _SHARED_OWNER_MIGRATED_TABLES.add(table)
            print(f"SHARED OWNER DATA READY table={table} migrated={getattr(result, 'count', None)}", flush=True)
            return True
        except Exception as exc:
            print(f"SHARED OWNER DATA MIGRATION ERROR table={table}: {exc}", flush=True)
            return False


def _drafts_load(uid):
    if not supabase:
        return []
    if is_admin(uid):
        _ensure_shared_owner_table(DRAFT_TABLE)
    try:
        query = supabase.table(DRAFT_TABLE).select("id,data,created_at,updated_at")
        rows = query.in_("admin_id", _owner_data_scope_ids(uid)).order("updated_at", desc=True).execute().data or []
        drafts = []
        for row in rows:
            data = row.get("data")
            if isinstance(data, dict):
                item = dict(data)
                item["id"] = str(row.get("id") or item.get("id"))
                item["created_at"] = row.get("created_at") or item.get("created_at")
                item["updated_at"] = row.get("updated_at") or item.get("updated_at")
                item["created_by"] = int(uid)
                if _ensure_fixed_post_destination(item):
                    draft_save(item)
                drafts.append(item)
        return drafts
    except Exception as exc:
        print(f"DRAFT LOAD ERROR: {exc}", flush=True)
        return []


def new_draft(uid):
    return {
        "id": "b2_" + uuid.uuid4().hex[:16],
        "post_style": "normal",
        "name": "",
        "name_entities": [],
        "title": "",
        "title_entities": [],
        "rich_title_format": "",
        "rich_title_content": "",
        "rich_title_title_html": "",
        "rich_is_rtl": False,
        "media": None,
        "embed_url": "",
        "embed_style": "inside", "embed_position": "bottom",
        "buttons": [[]],
        "button_items": [],
        "buttons_mode": "inline",
        "button_row_formats": [1],
        "button_row_explicit": [False],
        "button_format": None,
        "targets": [copy.deepcopy(_FIXED_POST_DESTINATION)],
        "target": _FIXED_POST_DESTINATION_ID,
        "target_type": "chat",
        "target_name": "Fixed Destination",
        "target_link": "",
        "created_by": int(uid),
        "created_at": time.time(),
        "updated_at": time.time(),
    }


def draft_load(pid, uid):
    edit_key = (int(uid), str(pid))
    with EDIT_DRAFTS_LOCK:
        if edit_key in EDIT_DRAFTS:
            return copy.deepcopy(EDIT_DRAFTS[edit_key])
    key = _owner_data_cache_key(pid, uid)
    now = time.time()
    with CACHE_LOCK:
        cached = DRAFT_CACHE.get(key)
        if cached and now - cached[0] < DRAFT_CACHE_TTL:
            value = copy.deepcopy(cached[1])
            if value:
                value["created_by"] = int(uid)
                if _ensure_fixed_post_destination(value):
                    draft_save(value)
            return value
    if not supabase:
        return None
    if is_admin(uid):
        _ensure_shared_owner_table(DRAFT_TABLE)
    try:
        query = supabase.table(DRAFT_TABLE).select("id,data,created_at,updated_at")
        rows = query.eq("id", str(pid)).in_("admin_id", _owner_data_scope_ids(uid)).limit(1).execute().data or []
        if not rows:
            with CACHE_LOCK:
                DRAFT_CACHE[key] = (time.time(), None)
            return None
        row = rows[0]
        d = dict(row.get("data") or {})
        d["id"] = str(row.get("id") or d.get("id"))
        d["created_by"] = int(uid)
        d["created_at"] = row.get("created_at") or d.get("created_at")
        d["updated_at"] = row.get("updated_at") or d.get("updated_at")
        info=d.get("last_delivery")
        try:
            expired=isinstance(info,dict) and float(info.get("edit_until") or 0) <= time.time()
        except Exception:
            expired=False
        if expired:
            d.pop("last_delivery",None)
            draft_save(d)
        items = _media_items_get(d)
        d["media_items"] = items[:1]
        d["media"] = copy.deepcopy(items[0]) if items else None
        d["media_layout"] = "separate"
        _button_state_sync(d)
        d["post_style"]="normal"
        if _ensure_fixed_post_destination(d):
            draft_save(d)
        with CACHE_LOCK:
            DRAFT_CACHE[key] = (time.time(), copy.deepcopy(d))
        return d
    except Exception as exc:
        print(f"DRAFT LOAD ERROR: {exc}", flush=True)
        return None


def draft_save(draft):
    if draft.get("edit_target") and draft.get("edit_cover_target") and draft["edit_cover_target"] != (_edit_video_item(draft) or {}).get("file_id"):
        for key in ("edit_cover_target", "edit_cover_document", "edit_cover_file_id"):
            draft.pop(key, None)
    if draft.get("edit_target"):
        _button_state_sync(draft)
        key=(int(draft.get("created_by") or 0),str(draft.get("id") or ""))
        with EDIT_DRAFTS_LOCK:
            EDIT_DRAFTS[key]=copy.deepcopy(draft)
        return True
    if not supabase:
        print("DRAFT SAVE ERROR: Supabase is not configured", flush=True)
        return False
    try:
        items = _media_items_get(draft)
        draft["media_items"] = items[:1]
        draft["media"] = copy.deepcopy(items[0]) if items else None
        draft["media_layout"] = "separate"
        _button_state_sync(draft)
        draft["post_style"]="normal"
        uid = int(draft["created_by"])
        if is_admin(uid):
            _ensure_shared_owner_table(DRAFT_TABLE)
        owner_data_id = BOT_WIDE_OWNER_ID if is_admin(uid) else uid
        payload = dict(draft)
        payload.pop("created_by", None)
        payload.pop("created_at", None)
        payload.pop("updated_at", None)
        with DRAFT_LOCK:
            supabase.table(DRAFT_TABLE).upsert({
                "id": str(draft["id"]),
                "admin_id": owner_data_id,
                "data": payload,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="id").execute()
        cached = dict(draft)
        cached["created_by"] = uid
        with CACHE_LOCK:
            DRAFT_CACHE[_owner_data_cache_key(draft["id"], uid)] = (time.time(), copy.deepcopy(cached))
        return True
    except Exception as exc:
        print(f"DRAFT SAVE ERROR: {exc}", flush=True)
        return False


TEMPLATE_TABLE = "b2_post_templates"
_TEMPLATE_FIELDS = (
    "embed_url", "embed_style", "embed_position", "embed_size",
    "title", "title_entities", "rich_title_format", "rich_title_content",
    "rich_title_title_html", "rich_is_rtl", "rich_media", "media_items", "media", "button_items", "buttons",
    "button_row_formats", "button_row_explicit", "button_format", "buttons_mode",
)


def _templates_load(uid):
    if not supabase:
        return []
    if is_admin(uid):
        _ensure_shared_owner_table(TEMPLATE_TABLE)
    try:
        query=supabase.table(TEMPLATE_TABLE).select("id,name,data,created_at,updated_at")
        rows=(query.in_("admin_id",_owner_data_scope_ids(uid))
              .order("updated_at",desc=True).limit(20).execute().data or [])
        return [dict(row) for row in rows if isinstance(row,dict)]
    except Exception as exc:
        print(f"POST TEMPLATE LOAD ERROR uid={uid}: {exc}",flush=True)
        return []


def _template_save(draft, uid, name):
    if not supabase:
        return False
    try:
        if is_admin(uid):
            _ensure_shared_owner_table(TEMPLATE_TABLE)
        owner_data_id = BOT_WIDE_OWNER_ID if is_admin(uid) else int(uid)
        _button_state_sync(draft)
        snapshot={key:copy.deepcopy(draft.get(key)) for key in _TEMPLATE_FIELDS if key in draft}
        items=_media_items_get(draft)
        snapshot["media_items"]=copy.deepcopy(items)
        snapshot["media"]=copy.deepcopy(items[0]) if items else None
        template_id="b2t_"+uuid.uuid4().hex[:16]
        now=datetime.now(timezone.utc).isoformat()
        supabase.table(TEMPLATE_TABLE).upsert({
            "id":template_id,"admin_id":owner_data_id,
            "name":str(name or "Post Template").strip()[:60] or "Post Template",
            "data":snapshot,"created_at":now,"updated_at":now,
        },on_conflict="id").execute()
        return template_id
    except Exception as exc:
        print(f"POST TEMPLATE SAVE ERROR uid={uid}: {exc}",flush=True)
        return False


def _template_apply(draft, uid, template_id):
    if not supabase:
        return False
    if is_admin(uid):
        _ensure_shared_owner_table(TEMPLATE_TABLE)
    try:
        query=supabase.table(TEMPLATE_TABLE).select("id,data")
        rows=(query.eq("id",str(template_id))
              .in_("admin_id",_owner_data_scope_ids(uid))
              .limit(1).execute().data or [])
        if not rows:
            return False
        snapshot=rows[0].get("data") or {}
        if not isinstance(snapshot,dict):
            return False
        draft.update(embed_url="", embed_style="inside", embed_position="bottom", embed_size="large")
        for key in _TEMPLATE_FIELDS:
            if key in snapshot:
                draft[key]=copy.deepcopy(snapshot[key])
        items=_media_items_get(draft)
        draft["media_items"]=items
        draft["media"]=copy.deepcopy(items[0]) if items else None
        draft["updated_at"]=time.time()
        return bool(draft_save(draft))
    except Exception as exc:
        print(f"POST TEMPLATE APPLY ERROR uid={uid}: {exc}",flush=True)
        return False


def draft_delete(pid, uid):
    with EDIT_DRAFTS_LOCK:
        if EDIT_DRAFTS.pop((int(uid),str(pid)),None) is not None:
            return True
    if not supabase:
        return False
    if is_admin(uid):
        _ensure_shared_owner_table(DRAFT_TABLE)
    try:
        with DRAFT_LOCK:
            query=supabase.table(DRAFT_TABLE).delete()
            result=query.eq("id", str(pid)).in_("admin_id", _owner_data_scope_ids(uid)).execute()
            with CACHE_LOCK:
                DRAFT_CACHE.pop(_owner_data_cache_key(pid, uid), None)
        return bool(result.data or getattr(result, "count", 0))
    except Exception as exc:
        print(f"DRAFT DELETE ERROR: {exc}", flush=True)
        return False


# ---------------------------------------------------------------------------
# B2 UI
# ---------------------------------------------------------------------------
def root_menu_rows(root_admin=True):
    """Single source of truth for /start and every feature's Back -> root."""
    rows = [[btn("FONT", "font"), btn("POST", "post")]]
    if root_admin:
        rows.append([btn("SETTINGS", "settings")])

    if root_admin:
        rows.extend([
            [btn("ACCESS", "users", emoji_key="5942877472163892475"), btn("NON-USER MESSAGE", "nonuser_message")],
            [btn("COPY", "admin_feature:copy")],
            [btn("EDIT POST", "admin_feature:edit"), btn("ANIME", "admin_feature:anime")],
            [btn("CHANGE", "admin_feature:change"), btn("DRAFTS", "admin_feature:drafts")],
            [btn("SCAN", "admin_feature:scan")],
        ])
    return rows


def settings_menu_rows():
    """One entry per distinct feature; Drafts remains inside Post."""
    return [
        [btn("POST", "post"), btn("FONT", "font")],
        [btn("ACCESS", "users"), btn("NON-USER MESSAGE", "nonuser_message")],
        [btn("COPY", "settings_feature:copy"), btn("EXTRACT", "settings_feature:extract")],
        [btn("CHANGE", "settings_feature:change"), btn("SCAN", "settings_feature:scan")],
        [btn("EDIT POST", "settings_feature:edit"), btn("ANIME", "settings_feature:anime")],
        [btn("FAKE", "settings_feature:fake"), btn("DETAILS", "settings_feature:details")],
        [btn("EXPORT", "settings_feature:export"), btn("Auto Settings", "as:open")],
        [btn("BACK", "root")],
    ]


def settings_menu(uid, chat_id, mid=None):
    if not is_admin(uid):
        return False
    text = "<b><u>BOT SETTINGS</u></b>\n\n<i>Open a feature below. Each feature appears once; its sub-options stay inside that feature.</i>"
    rows = settings_menu_rows()
    if mid:
        return edit(chat_id, mid, text, rows, uid=uid)
    return command_panel_send(uid, chat_id, text, rows)


def admin_root(chat_id, mid=None, root_admin=True):
    rows = root_menu_rows(root_admin)
    text = _page_text("admin_root" if root_admin else "user_root")
    return edit(chat_id, mid, text, rows) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0, chat_id, text, rows)

FONT_EMOJI_IDS={"1":"5471883477219549006","2":"5260426225599405269","3":"5431376038628171216","4":"5471952986970267163","5":"5472164874886846699","6":"5470177992950946662","7":"5469718869536940860","8":"5226512880362332956","9":"5373098009640836781","10":"5334882760735598374","11":"5377844313575150051","12":"5471978009449731768","13":"5471952986970267163","14":"5379679518740978720","15":"5467480195143310096","16":"5350460637182993292","17":"5469741319330996757","18":"5190498849440931467","19":"5359441070201513074","20":"5458799228719472718","21":"5467406098367521267","22":"5375163339154399459","23":"5470060791883374114","24":"5373039692574893940","25":"5334882760735598374"}
FONT_FIRST_PAGE_SIZE = 26
FONT_TOTAL_PAGES = 1


def _font_page_styles(page=1):
    """The font picker has one canonical page containing exactly 26 styles."""
    return FONT_STYLES[:FONT_FIRST_PAGE_SIZE]


def _font_keyboard(page=1):
    rows = []
    styles = _font_page_styles(1)
    for offset in range(0, len(styles), 2):
        group = styles[offset:offset + 2]
        rows.append([
            btn(_font_button_label(label, sid), f"font_style:{sid}",
                emoji_key=FONT_EMOJI_IDS.get(str(sid)))
            for sid, label in group
        ])
    rows.append([btn("Back", "root")])
    return rows


def font_menu(chat_id, mid=None, page=1):
    text = _page_text("font_menu", **{"Font Count": len(FONT_STYLES)})
    rows = _font_keyboard(1)
    return edit(chat_id, mid, text, rows) if mid else panel_send(_panel_uid_for_chat(chat_id) or 0, chat_id, text, rows)


def font_prompt(uid,chat_id,mid,style_id):
    _set_session(uid,{"flow":"font","step":"text","style":str(style_id),"menu_mid":mid})
    label = _font_button_label(dict(FONT_STYLES).get(str(style_id), "Selected Style"), style_id)
    return edit(chat_id,mid,_page_text("font_prompt",**{"Selected Style":label}),[[btn("Back","font")]])

def post_menu_rows(owner=False):
    rows = [[btn("New Post", "post_new"), btn("Import Post", "post_import")],
            [btn("Drafts", "post_drafts")]]
    if owner:
        rows[-1].append(btn("HTML Widget", "post_widget"))
    return rows + [[btn("Back", "root")]]


def post_menu(chat_id, mid=None, uid=None):
    uid = uid or _panel_uid_for_chat(chat_id) or chat_id
    rows = post_menu_rows(is_admin(uid))
    text = _page_text("post_menu")
    if mid:
        return edit(chat_id, mid, text, rows, uid=uid)
    return command_panel_send(uid, chat_id, text, rows)


def _send_widget(uid, msg):
    try:
        source = widget.read_input(msg, tg, _tg_session(), BOT_TOKEN)
        result = tg("sendWidget", widget.build_payload(uid, source, allow_queries=True))
    except UnicodeDecodeError:
        return send(uid, "Save your HTML as UTF-8 and try again.")
    except ValueError as exc:
        return send(uid, str(exc))
    except requests.RequestException:
        return send(uid, "Telegram could not download the HTML file. Try again.")
    if not result.get("ok"):
        return send(uid, "Widget failed. " + str(result.get("description", ""))[:240])
    _clear_session(uid)
    return send(uid, "✨ Widget sent.")


def _builder_preview_record(uid,pid):
    key=(int(uid),str(pid))
    with BUILDER_PREVIEWS_LOCK:
        record=copy.deepcopy(BUILDER_PREVIEWS.get(key))
    if record:
        return record
    # Edit drafts are process-local by design. Keep their preview reference
    # alongside the in-memory draft so builder refreshes can recover tracking
    # if the preview cache entry is temporarily cleared.
    with EDIT_DRAFTS_LOCK:
        draft=EDIT_DRAFTS.get(key)
        saved=draft.get("_preview_ref") if isinstance(draft,dict) else None
        if isinstance(saved,dict) and saved.get("chat_id") and saved.get("message_id"):
            return copy.deepcopy(saved)
    return None

def _builder_preview_store(uid,pid,chat_id,message_id,method,message_ids=None,signature=None):
    key=(int(uid),str(pid))
    record={"chat_id":int(chat_id),"message_id":int(message_id),"method":str(method)}
    if message_ids:
        record["message_ids"]=[int(x) for x in message_ids if int(x or 0)]
    if signature:
        record["signature"]=str(signature)
    with BUILDER_PREVIEWS_LOCK:
        BUILDER_PREVIEWS[key]=copy.deepcopy(record)
    # Preview messages are managed by the preview lifecycle, not by transient
    # prompt cleanup. Avoid keeping duplicate IDs in the transient registry.
    try:
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            tracked = PRIVATE_TRANSIENT_MESSAGES.get(int(chat_id), [])
            preview_ids = set(record.get("message_ids") or [record.get("message_id")])
            preview_ids.add(int(message_id))
            PRIVATE_TRANSIENT_MESSAGES[int(chat_id)] = [
                int(mid) for mid in tracked if int(mid) not in preview_ids
            ]
    except Exception:
        pass
    with EDIT_DRAFTS_LOCK:
        draft=EDIT_DRAFTS.get(key)
        if isinstance(draft,dict):
            draft["_preview_ref"]=copy.deepcopy(record)

DRAFT_PANEL_KEY_PREFIX = "fontpost:draft_panels:"

def _draft_panel_refs_load(uid, pid):
    key = DRAFT_PANEL_KEY_PREFIX + str(int(uid)) + ":" + str(pid)
    value = _setting(key, {})
    return dict(value) if isinstance(value, dict) else {}

def _draft_panel_refs_save(uid, pid, refs):
    key = DRAFT_PANEL_KEY_PREFIX + str(int(uid)) + ":" + str(pid)
    clean = {}
    for name in ("preview", "builder"):
        item = refs.get(name) if isinstance(refs, dict) else None
        if isinstance(item, dict) and item.get("chat_id") and item.get("message_id"):
            clean[name] = {"chat_id": int(item["chat_id"]), "message_id": int(item["message_id"])}
            if name == "preview":
                clean[name].update({k: item[k] for k in ("message_ids", "method") if k in item})
    _save_setting(key, clean, actor_uid=uid)
    return clean

def _draft_panel_refs_clear(uid, pid):
    _save_setting(DRAFT_PANEL_KEY_PREFIX + str(int(uid)) + ":" + str(pid), {}, actor_uid=uid)

def _draft_panel_delete_refs(uid, pid):
    refs = _draft_panel_refs_load(uid, pid)
    for key, item in refs.items():
        # The active Builder panel is never deleted during ordinary navigation
        # or draft deletion. It is reused for the next screen; /commands is the
        # only path that intentionally starts a fresh panel.
        if key in {"builder", "preview"} or not isinstance(item, dict):
            continue
        try:
            cid, mid = int(item.get("chat_id") or 0), int(item.get("message_id") or 0)
            if cid and mid:
                tg("deleteMessage", {"chat_id": cid, "message_id": mid})
        except Exception as exc:
            print(f"DRAFT PANEL DELETE ERROR uid={uid} pid={pid}: {exc}", flush=True)
    _draft_panel_refs_clear(uid, pid)
    _builder_preview_clear(uid, pid)

def _delete_builder_preview_messages(chat_id, message_ids, uid=None):
    """Delete every preview ID in Bot API-sized batches and retain failures."""
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        return []
    ids = list(dict.fromkeys(int(x) for x in (message_ids or []) if int(x or 0)))
    failed = []
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        result = tg("deleteMessages", {"chat_id": chat_id, "message_ids": batch})
        if result.get("ok"):
            continue
        # One un-deletable ID should not prevent deletion of the rest of a batch.
        for message_id in batch:
            individual = tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
            if not individual.get("ok"):
                description = str(individual.get("description") or "").lower()
                if "message to delete not found" not in description and "message_id_invalid" not in description:
                    failed.append(message_id)
        if failed:
            print(f"BUILDER PREVIEW DELETE ERROR uid={uid} chat={chat_id}: {result}", flush=True)
    if failed and chat_id in ADMIN_IDS:
        with PRIVATE_TRANSIENT_MESSAGES_LOCK:
            current = PRIVATE_TRANSIENT_MESSAGES.setdefault(chat_id, [])
            PRIVATE_TRANSIENT_MESSAGES[chat_id] = list(dict.fromkeys(current + failed))
    return failed


def _builder_preview_clear(uid,pid=None):
    with BUILDER_PREVIEWS_LOCK:
        keys=[k for k in BUILDER_PREVIEWS if k[0]==int(uid) and (pid is None or k[1]==str(pid))]
        records=[BUILDER_PREVIEWS.pop(k,None) for k in keys]
    for key, record in zip(keys, records):
        with EDIT_DRAFTS_LOCK:
            draft = EDIT_DRAFTS.get(key)
            if draft:
                draft.pop("_preview_ref", None)
        if not draft:
            refs = _draft_panel_refs_load(uid, key[1])
            if refs.pop("preview", None):
                _draft_panel_refs_save(uid, key[1], refs)
        if not record:
            continue
        try:
            ids = list(dict.fromkeys(
                int(x) for x in (record.get("message_ids") or [record.get("message_id")])
                if int(x or 0)
            ))
            _delete_builder_preview_messages(record.get("chat_id"), ids, uid)
        except Exception as exc:
            print(f"BUILDER PREVIEW DELETE ERROR uid={uid}: {exc}",flush=True)

def _builder_preview_payload(d,chat_id):
    title_template=_post_count_template(d)
    next_count=_post_count_next_value(title_template,d.get("title_count") or 0)
    payload=publish_payload(d,chat_id,count_value=next_count,preview=True)
    return payload

def _retire_other_previews(uid, chat_id, pid):
    with BUILDER_PREVIEWS_LOCK:
        stale = [key[1] for key, record in BUILDER_PREVIEWS.items()
                 if key[0] == int(uid) and key[1] != str(pid) and record.get("chat_id") == int(chat_id)]
    for other in stale:
        _builder_preview_clear(uid, other)



def _builder_preview_refresh(uid, chat_id, d):
    pid = str(d.get("id") or "")
    if not pid:
        return None
    with _update_user_lock(uid):
        record = _builder_preview_record(uid, pid)
        refs = {} if d.get("edit_target") else _draft_panel_refs_load(uid, pid)
        record = record or refs.get("preview")
        payload = _builder_preview_payload(d, chat_id)
        if not payload:
            if record and not any(d.get(k) for k in ("title","rich_title_content","media","media_items","embed_url")):
                _builder_preview_clear(uid, pid)
            return None
        method, data = payload
        data = dict(data, chat_id=chat_id)
        signature = preview_ui.signature(method, data)
        active = _active_panel_for_chat(chat_id)
        if record and active and active[1] in (record.get("message_ids") or [record.get("message_id")]):
            record = None
        if record and record.get("signature") == signature:
            return record["message_id"]
        ids = preview_ui.refresh(
            _content_tg, lambda cid, mids: _delete_builder_preview_messages(cid, mids, uid),
            record, method, data)
        if not ids:
            send(chat_id, "Could not refresh the preview. Check the content and try again.")
            return None
        _retire_other_previews(uid, chat_id, pid)
        _builder_preview_store(uid, pid, chat_id, ids[0], method, ids, signature)
        if not d.get("edit_target"):
            refs["preview"] = {"chat_id": chat_id, "message_id": ids[0],
                               "message_ids": ids, "method": method}
            _draft_panel_refs_save(uid, pid, refs)
        return ids[0]


def _destination_resolve_names(d, refresh=False):
    """Resolve missing labels, or refresh every destination when a draft opens."""
    targets=_destination_targets(d)
    changed=False
    for item in targets:
        if item["type"]=="channel" and str(item["id"])==_FIXED_POST_DESTINATION_ID:
            continue
        old_name=str(item.get("title") or "").strip()
        if old_name and not refresh:
            continue
        dtype=str(item.get("type") or "")
        target=str(item.get("id") or "").strip()
        if not target:
            continue
        # Destination names are draft-owned. Refresh only at explicit draft-open.
        info=tg("getChat",{"chat_id":target})
        chat=(info.get("result") or {}) if info.get("ok") else {}
        name=str(chat.get("title") or chat.get("first_name") or chat.get("username") or "").strip()
        # Keep the last known good label if Telegram lookup temporarily fails.
        if not name:
            name=old_name or {"channel":"Channel","group":"Group","user":"User"}.get(dtype,"Chat")
        if name != old_name:
            item["title"]=name
            changed=True
    if changed:
        _destination_sync_legacy(d,targets)
        d["updated_at"]=time.time()
        draft_save(d)
    return d


def _destination_display_name(d):
    dtype=str(d.get("target_type") or "").strip()
    target=str(d.get("target") or "").strip()
    if not target or dtype not in {"chat","user"}:
        return "Not set"
    saved_name=str(d.get("target_name") or d.get("title") or "").strip()
    if saved_name:
        return saved_name
    return "User" if dtype=="user" else "Chat"


def _destination_display_label(d):
    targets=_destination_targets(d)
    if not targets:
        return "Not set"
    names=[]
    for item in targets:
        names.append(_destination_display_name({
            "target_type":"user" if item["type"]=="user" else "chat",
            "target":item["id"],
            "target_name":item.get("title") or "",
        }))
    return " / ".join(names)[:500]


def _edit_video_item(d):
    items = _media_items_get(d)
    if len(items) != 1:
        return None
    item = items[0]
    mime = item.get("mime_type") or ""
    if item["file_id"] == d.get("edit_original_media_file_id"):
        mime = mime or d.get("edit_original_media_mime_type") or ""
    if item["type"] == "video" or (item["type"] == "document" and mime.lower().startswith("video/")):
        return item
    return None


def _edit_button_snapshot(d):
    return {k: copy.deepcopy(v) for k, v in d.items() if k.startswith("button")}


def _edit_video_cover(payload, item, image_document):
    # Telegram file IDs cannot be reused across document, photo and video types.
    if item["type"] != "document" and not image_document:
        return tg("editMessageMedia", payload)
    from contextlib import ExitStack
    from features import change
    from PIL import Image
    try:
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            files = {}
            media = copy.deepcopy(payload["media"])
            if item["type"] == "document":
                path = os.path.join(folder, "video")
                change._download_cover(BOT_TOKEN, item["file_id"], path)
                files["video"] = ("video.mp4", stack.enter_context(open(path, "rb")), item["mime_type"])
                media["media"] = "attach://video"
            if image_document:
                path = os.path.join(folder, "image")
                change._download_cover(BOT_TOKEN, media["cover"], path)
                with Image.open(path) as image:
                    image.convert("RGB").save(path + ".jpg", "JPEG", quality=95)
                files["cover"] = ("cover.jpg", stack.enter_context(open(path + ".jpg", "rb")), "image/jpeg")
                media["cover"] = "attach://cover"
            data = dict(payload, media=json.dumps(media))
            if "reply_markup" in data:
                data["reply_markup"] = json.dumps(data["reply_markup"])
            return change._telegram_http_post(change.API.format(BOT_TOKEN) + "/editMessageMedia",
                                               data=data, files=files, timeout=300).json()
    except Exception:
        return {"ok": False, "description": "Cover upload could not be confirmed. Check the post and Telegram document size limits."}


def builder(chat_id,mid,d):
    # Reuse the same Builder panel on every navigation/back/delivery return.
    # A fresh panel is created only when no active panel exists (e.g. /commands).
    uid=int(d.get("created_by") or 0)
    pid=str(d.get("id") or "")
    active_panel=_active_panel_for_chat(chat_id)
    active_mid=int(active_panel[1] or 0) if active_panel and int(active_panel[0])==int(uid) else 0
    # After a process restart the in-memory active-panel registry is empty, but
    # a callback still carries the actual clicked message ID. Adopt and edit it
    # instead of creating a duplicate panel.
    if not active_mid and mid:
        try:
            active_mid=int(mid)
            _remember_panel(uid,chat_id,active_mid)
        except (TypeError,ValueError):
            active_mid=0
    media_items=_media_items_get(d)
    media=d.get("media") or (media_items[0] if media_items else {})
    media_state="None" if not media_items else str(media_items[0].get("type") or "Media").title()
    edit_mode=bool(d.get("edit_target"))
    # Keep Builder navigation network-free. Legacy destination names are
    # resolved when the Destination panel is opened, not before every render.
    destination_name=(str(d.get("edit_destination_name") or "Unknown channel") if edit_mode else _destination_display_label(d))
    rows=([
        [btn("Title",f"p_title_menu:{d['id']}",emoji_key="5334882760735598374"),
         btn("Media",f"p_media:{d['id']}",emoji_key="5375074927252621134")],
        [btn("Buttons",f"p_buttons:{d['id']}",emoji_key="5436275698664759373")],
        [btn("Links",f"p_btn_links:{d['id']}",emoji_key="5375129357373165375")],
        [btn("Save Edit",f"p_edit_save:{d['id']}",emoji_key="5445284980978621387")],
        [btn("Cancel Edit", f"p_edit_cancel:{pid}"), btn("Back", f"p_edit_back:{pid}")],
    ] if edit_mode else [
        [btn("Name",f"p_name:{d['id']}",emoji_key="5470060791883374114"),
         btn("Title",f"p_title_menu:{d['id']}",emoji_key="5334882760735598374")],
        [btn("Templates",f"p_templates:{d['id']}"),
         btn("Duplicate",f"p_duplicate:{d['id']}")],
        [btn("Media",f"p_media:{d['id']}",emoji_key="5375074927252621134"),
         btn("Import",f"p_import:{d['id']}",emoji_key="5431721976769027887")],
        [btn("Buttons",f"p_buttons:{d['id']}",emoji_key="5436275698664759373"),
         btn("Links",f"p_btn_links:{d['id']}",emoji_key="5375129357373165375")],
        [btn("Destination",f"p_dest:{d['id']}",emoji_key="5375129357373165375"),
         btn("Publish",f"p_publish:{d['id']}",emoji_key="5445284980978621387")],
        [btn("Delete Draft",f"p_delete:{d['id']}",emoji_key="5465665476971471368"),
         btn("Back","post_drafts",emoji_key="5469735272017043817")],
    ])
    if _edit_video_item(d):
        rows.insert(2, [btn("Change Cover" if edit_mode else "Cover", f"p_edit_cover:{pid}")])
    post_name=("Edit Post" if edit_mode else _render_custom_entities_for_ui(d.get("name") or "—",d.get("name_entities") or []))
    destination_name=_html_escape(destination_name)
    text=_page_text("post_builder",**{"Post Name":post_name,"Destination":destination_name})
    if d.get("embed_url"):
        text += "\n\n" + _embed_summary(d)
        rows.insert(2, [btn("Image Options", f"p_media:{pid}")])
    if edit_mode and d.get("edit_cover_file_id"):
        text += "\n\nNew cover selected. Tap Save Edit to apply."
    if active_mid:
        result=edit(chat_id,active_mid,text,rows,uid=uid)
        new_mid=active_mid if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower() else 0
    else:
        result=send(chat_id,text,rows)
        new_mid=int((result.get("result") or {}).get("message_id") or 0) if result.get("ok") else 0
        if new_mid:
            _remember_panel(uid,chat_id,new_mid)
    if new_mid:
        if not d.get("edit_target"):
            refs = _draft_panel_refs_load(uid, pid)
            refs["builder"] = {"chat_id": int(chat_id), "message_id": new_mid}
            _draft_panel_refs_save(uid, pid, refs)
        # Keep Preview separate and below the panel; unchanged preview payloads
        # are not edited or resent by _builder_preview_refresh.
        _builder_preview_refresh(uid,chat_id,d)
    return result

def drafts_menu(chat_id,mid,uid):
    # Keep the current preview in place while browsing drafts; deleting it here
    # makes a later preview recreation appear below the persistent Builder panel.
    drafts=_drafts_load(uid)
    rows=[]
    for d in drafts[:20]:
        # Use the exact Premium Emoji ID saved from the Post Name. This follows
        # the same btn(..., emoji_key=...) path used by the other working UI
        # buttons, rather than relying on the Unicode fallback character.
        name=str(d.get("name") or "Unnamed Post")
        ids=d.get("name_premium_emoji_ids") or []
        if not ids:
            ids=[_first_custom_emoji_id(d.get("name_entities") or [])]
        emoji_id=str(ids[0] or "").strip()
        label=name[:45].strip() or "Unnamed Post"
        draft_button = btn(label,f"p_open:{str(d.get('id'))}",emoji_key=emoji_id or None)
        # btn() formats navigation labels as Small Caps; draft names are
        # saved user content, so restore their exact original Unicode/font.
        draft_button["text"] = label
        draft_button["_user_button_text"] = True
        rows.append([draft_button])
    # Drafts has one canonical parent path, regardless of where it was opened.
    rows.append([btn("New Post","post_new"),btn("Back","post")])
    return edit(chat_id,mid,_page_text("drafts_menu",**{"Draft Count":len(drafts)}),rows)

def post_style_menu(chat_id,mid,d):
    current = str(d.get("post_style") or "normal").lower()
    normal_label = "Normal • Selected" if current == "normal" else "Normal"
    styled_label = "Styled • Selected" if current == "rich" else "Styled"
    rows = [
        [btn(normal_label,f"p_style_set:{d['id']}:normal",emoji_key="6181690847961027504")],
        [btn(styled_label,f"p_style_set:{d['id']}:rich",emoji_key="5431456208487716895")],
        [btn("Back",f"p_open:{d['id']}",emoji_key="5469735272017043817",style="primary")],
    ]
    text = "POST STYLE\n━━━━━━━━━━━━━━━━━━\n\nCurrent: <code>"+_html_escape("Styled" if current=="rich" else "Normal")+"</code>\n\nNormal uses the regular layout; Styled uses rich layout. Premium emojis stay unchanged."
    return edit(chat_id,mid,text,rows)


def _link_embed(d):
    return bool(d.get("embed_url") and d.get("embed_style") == "link"
                and d.get("rich_title_format") not in ("html", "markdown"))


def _embed_summary(d):
    position = d.get("embed_position", "bottom")
    label = "Linked Embed" if d.get("embed_style")=="link" else "Normal Embed"
    if _link_embed(d):
        label += " · " + ("Small" if d.get("embed_size")=="small" else "Large") + " preferred"
    return label + " · " + (f"After line {position}" if isinstance(position, int) else position.title())


def _embed_controls(d, rows):
    pid = d["id"]
    def option(label, action, selected=False):
        return btn(("✓ " if selected else "") + label, f"p_embed:{pid}:{action}",
                   style="success" if selected else "primary")
    pos = d.get("embed_position", "bottom")
    linked = d.get("embed_style") == "link"
    rows.insert(0, [option("Linked Embed", "link", linked), option("Normal Embed", "inside", not linked)])
    if _link_embed(d):
        small = d.get("embed_size") == "small"
        rows.insert(1, [option("Small", "small", small), option("Large", "large", not small)])
    if d.get("rich_title_format") not in ("html", "markdown"):
        if not _link_embed(d) and "\n" in d.get("title", ""):
            rows.insert(1, [option("Move Up", "up"), option("Move Down", "down")])
    rows.insert(1, [option("Above Text", "top", pos == "top"), option("Below Text", "bottom", pos == "bottom")])


def _set_embed_option(d, action):
    if not _embed_block(d.get("embed_url")):
        return False
    lines = str(d.get("title") or "").count("\n") + 1
    pos = d.get("embed_position", "bottom")
    rich = d.get("rich_title_format") in ("html", "markdown")
    if action in ("top", "bottom"):
        d["embed_position"] = action
    elif action in ("small", "large") and _link_embed(d):
        d["embed_size"] = action
    elif action in ("link", "inside"):
        d["embed_style"] = action
        if action == "link" and isinstance(pos, int):
            d["embed_position"] = "bottom"
    elif action in ("up", "down") and not rich and not _link_embed(d):
        index = pos if isinstance(pos, int) else (0 if pos == "top" else lines)
        index = min(lines, index) + (-1 if action == "up" else 1)
        d["embed_position"] = "top" if index <= 0 else "bottom" if index >= lines else index
    else:
        return False
    return True


def _choose_post_media(uid, cid, mid, d):
    pid = d["id"]
    if d.get("embed_url"):
        return _open_media_prompt(uid, cid, mid, d)
    if (d.get("edit_target") or {}).get("has_media"):
        return _open_media_prompt(uid, cid, mid, d, "normal")
    rows = [[btn("Normal", f"p_pickmedia:{pid}:normal"), btn("Embed", f"p_pickmedia:{pid}:embed")]]
    if _media_items_get(d):
        rows.append([btn("Remove Media", f"p_media_remove:{pid}")])
    rows.append([btn("Back", f"p_open:{pid}")])
    return edit(cid, mid, "MEDIA\n\nNormal attaches a file. Embed places an image or video from a URL in your post.", rows)


def _open_media_prompt(uid,chat_id,mid,d,choice=None):
    pid = d["id"]
    items = _media_items_get(d)
    step = "media_replace" if items else "media"
    _prompt(uid,"post",step,mid=mid,pid=pid,return_cb=f"p_open:{pid}", **({"media_choice":choice} if choice else {}), **({"media_index":0} if items else {}))
    rows = [[btn("Back", f"p_open:{pid}")]]
    if items or d.get("embed_url"):
        rows.insert(0, [btn("Remove Media", f"p_media_remove:{pid}")])
    hint = "Send a file to attach it, or paste a direct image or video URL to embed it inside the post."
    if (d.get("edit_target") or {}).get("has_media"):
        hint = "Send replacement media. Existing media posts cannot be converted to embedded text in place."
    elif d.get("rich_title_content"):
        hint = "Paste a direct image or video URL to embed it in this rich post."
    if choice == "normal":
        hint = "Upload a photo, video or file."
    elif choice == "embed":
        hint = "Paste a public HTTP(S) image or video URL."
    if d.get("embed_url"):
        _embed_controls(d, rows)
        hint = _embed_summary(d) + "\n\n" + hint
    return edit(chat_id, mid, ("REPLACE MEDIA #1" if items or d.get("embed_url") else "ADD MEDIA") + "\n\n" + hint, rows)

def post_emojis_menu(chat_id, mid, d, page=1):
    text = (
        '<tg-emoji emoji-id="5874948844935974490">⭐️</tg-emoji> EMOJI PACKS REMOVED\n\n'
        "Emoji-pack importing and browsing are no longer available."
    )
    return edit(chat_id, mid, text, [[btn("Back", f"p_open:{d['id']}")]])


def post_emoji_pack_detail(chat_id, mid, d, slug, pack, page=1):
    items = [item for item in (pack.get("emojis") or []) if isinstance(item, dict) and item.get("custom_emoji_id")]
    per_page = 95
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    try:
        page = int(page or 1)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    visible = items[start:start + per_page]
    key = _emoji_pack_callback_key(slug)
    rows, row = [], []
    for item in visible:
        emoji_id = str(item.get("custom_emoji_id"))
        row.append(btn("⠀", copy_text="{"+emoji_id+"}", emoji_key=emoji_id))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 1:
        nav.append(btn("Previous", f"p_emojipack:{d['id']}:{key}:{page-1}"))
    if page < total_pages:
        nav.append(btn("Next", f"p_emojipack:{d['id']}:{key}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([btn("Back", f"p_emojis:{d['id']}")])
    text = _emoji_pack_display_html(pack, slug) + "\n━━━━━━━━━━━━━━━━━━\n\n" + EMOJI_PACK_INSTRUCTIONS + f" Page {page}/{total_pages}"
    return edit(chat_id, mid, text, rows)


def _button_items_get(d):
    items=d.get("button_items")
    if isinstance(items,list): return items
    rows=d.get("buttons") or []
    items=[copy.deepcopy(b) for row in rows for b in (row or []) if isinstance(b,dict)]
    d["button_items"]=items
    old=d.get("button_format")
    if isinstance(old,int) and old in {1,2,3,4,5} and items:
        fmt=int(old);formats=[min(fmt,len(items)-i) for i in range(0,len(items),fmt)]
        d["button_row_formats"]=formats or [1];d["button_row_explicit"]=[True]*len(d["button_row_formats"])
    else:
        formats=[len(row or []) for row in rows if row]
        d["button_row_formats"]=[min(5,max(1,int(n))) for n in formats] or [1]
        d["button_row_explicit"]=[True]*len(d["button_row_formats"]) if formats else [False]
    d["button_format"]=None
    return items

def _normalize_button_premium_emoji(button):
    """Keep exactly one Premium Emoji on a Post Button."""
    if not isinstance(button, dict):
        return
    ids = _button_custom_emoji_ids(button)
    if ids:
        first = str(ids[0]).strip()
        button["custom_emoji_ids"] = [first]
        button["custom_emoji_id"] = first
        button.pop("rich_text", None)
    else:
        button.pop("custom_emoji_ids", None)
        button.pop("custom_emoji_id", None)
        button.pop("rich_text", None)

def _button_state_sync(d):
    # Final Row system:
    # - Row 1 always exists.
    # - A newly added Button never silently changes an already selected Row.
    # - A new Row is unlocked only after the current last Row's Format is
    #   explicitly selected.
    # - Each Row can contain 1..5 Buttons.
    # - The ordered button_items list remains the single source of truth.
    items=_button_items_get(d);total=len(items)
    for _button in items:
        _normalize_button_premium_emoji(_button)
    formats=list(d.get("button_row_formats") or [1])
    explicit=list(d.get("button_row_explicit") or [False]*len(formats))
    if len(explicit)<len(formats):
        explicit += [False]*(len(formats)-len(explicit))
    if len(formats)>len(explicit):
        explicit=explicit[:len(formats)]

    if not total:
        d["button_row_formats"]=[1]
        d["button_row_explicit"]=[False]
        d["buttons"]=[[]]
        d["button_format"]=None
        return d["buttons"]

    nf=[];ne=[];used=0
    for i,v in enumerate(formats):
        rem=total-used
        if rem<=0:
            break
        try:n=int(v)
        except (TypeError,ValueError):n=1
        n=max(1,min(5,n,rem))
        nf.append(n)
        ne.append(bool(explicit[i]))
        used+=n

    if not nf:
        nf=[1];ne=[False];used=1

    # Only the explicitly selected current last Row can unlock one next Row.
    # Never cascade-create Rows merely because more Buttons exist.
    if used<total and ne[-1]:
        nf.append(1)
        ne.append(False)

    d["button_row_formats"]=nf
    d["button_row_explicit"]=ne
    rows=[];off=0
    for n in nf:
        rows.append([copy.deepcopy(x) for x in items[off:off+n]])
        off+=n
    d["buttons"]=rows or [[]]
    d["button_format"]=None
    return d["buttons"]

def _button_index_from_ref(d,r,b):
    items=_button_items_get(d)
    try:
        if str(r)=="i":
            i=int(b);return i if 0<=i<len(items) else None
        ri=int(r);bi=int(b)
    except (TypeError,ValueError):return None
    rows=_button_state_sync(d)
    if 0<=ri<len(rows) and 0<=bi<len(rows[ri]):
        i=sum(len(x) for x in rows[:ri])+bi
        return i if i<len(items) else None
    return None

def _button_get(d,i):
    items=_button_items_get(d)
    try:i=int(i)
    except (TypeError,ValueError):return None
    return items[i] if 0<=i<len(items) else None

def _button_replace(d,i,value):
    items=_button_items_get(d)
    try:i=int(i)
    except (TypeError,ValueError):return False
    if not 0<=i<len(items):return False
    items[i]=copy.deepcopy(value);_button_state_sync(d);return True

def _button_append(d,value):
    # Adding a Button must immediately re-evaluate Row availability. If the
    # current last Row is explicitly configured, one new default Row is
    # unlocked for the newly available Button.
    _button_items_get(d).append(copy.deepcopy(value))
    _button_state_sync(d)

def _button_remove(d,i):
    items=_button_items_get(d)
    try:i=int(i)
    except (TypeError,ValueError):return False
    if not 0<=i<len(items):return False
    items.pop(i);_button_state_sync(d);return True

def _button_row_label(n):
    return "1 Button" if int(n)==1 else f"{int(n)} Buttons"

def _button_apply_row_format(d,ri,fmt):
    items=_button_items_get(d);total=len(items);_button_state_sync(d);formats=list(d.get("button_row_formats") or [1]);explicit=list(d.get("button_row_explicit") or [False]*len(formats))
    try:ri=int(ri);fmt=int(fmt)
    except (TypeError,ValueError):return False
    if not 0<=ri<len(formats) or not 1<=fmt<=5:return False
    available=total-sum(formats[:ri])
    if available<1 or fmt>available:return False
    old_len=len(formats);formats[ri]=fmt;explicit[ri]=True;nf=formats[:ri+1];ne=explicit[:ri+1];used=sum(nf)
    for j in range(ri+1,old_len):
        if used>=total:break
        rem=total-used;n=max(1,min(5,int(formats[j]),rem));nf.append(n);ne.append(bool(explicit[j]));used+=n
    if ri==old_len-1 and used<total:nf.append(1);ne.append(False)
    d["button_row_formats"]=nf;d["button_row_explicit"]=ne;_button_state_sync(d);return True

def _button_format_options(d,ri):
    # Format availability is based on all ordered Buttons remaining from this
    # Row onward, not on the currently rendered row size. This is what makes
    # Row 1 show both 1 Button and 2 Buttons as soon as a second Button exists.
    _button_state_sync(d)
    formats=list(d.get("button_row_formats") or [1])
    items=_button_items_get(d)
    try:ri=int(ri)
    except (TypeError,ValueError):return []
    if not 0<=ri<len(formats):return []
    used_before=sum(int(x) for x in formats[:ri])
    available=max(0,len(items)-used_before)
    return list(range(1,min(5,available)+1)) if available else []

def button_rows_menu(chat_id,mid,d):
    _button_state_sync(d);formats=list(d.get("button_row_formats") or [1])
    rows=[[btn(f"Row {i+1} • {_button_row_label(n)}",f"p_button_format:{d['id']}:{i}",emoji_key="5436275698664759373")] for i,n in enumerate(formats)]
    rows.append([btn("Back",f"p_buttons:{d['id']}",emoji_key="5469735272017043817",style="primary")])
    return edit(chat_id,mid,"BUTTON ROW\n━━━━━━━━━━━━━━━━━━\n\nSelect a row.",rows)

def button_format_menu(chat_id,mid,d,ri=0):
    _button_state_sync(d);formats=list(d.get("button_row_formats") or [1])
    try:ri=int(ri)
    except (TypeError,ValueError):ri=0
    if not 0<=ri<len(formats):return button_rows_menu(chat_id,mid,d)
    current=int(formats[ri]);opts=_button_format_options(d,ri)
    rows=[[btn(_button_row_label(n),f"p_button_format_set:{d['id']}:{ri}:{n}",emoji_key="6181690847961027504")] for n in opts]
    rows.append([btn("Back",f"p_button_format:{d['id']}",emoji_key="5469735272017043817",style="primary")])
    text="BUTTON ROW\n━━━━━━━━━━━━━━━━━━\n\nCurrent: "+_button_row_label(current)+". Choose the layout for row "+str(ri+1)+"."
    return edit(chat_id,mid,text,rows)

def buttons_menu(chat_id,mid,d):
    mode=str(d.get("buttons_mode") or "inline").lower()
    if mode not in {"inline","ephemeral"}:
        d["buttons_mode"]="inline";d["updated_at"]=time.time();draft_save(d);mode="inline"
    _builder_preview_refresh(int(d.get("created_by") or 0),chat_id,d)
    _button_state_sync(d);items=_button_items_get(d);rows=[]
    for start in range(0,len(items),2):
        ui=[]
        for i,item_data in enumerate(items[start:start+2],start=start):
            x={"text":str(item_data.get("text") or "Button")[:64],"callback_data":f"p_btn_edit:{d['id']}:i:{i}","_preserve_button_content":True,"_user_button_text":True}
            ids=_button_custom_emoji_ids(item_data);eid=str(ids[0]) if ids else ""
            if eid.isdigit():x["icon_custom_emoji_id"]=eid
            if item_data.get("style") in {"success","primary","danger"}:x["style"]=item_data["style"]
            ui.append(x)
        rows.append(ui)
    mode=str(d.get("buttons_mode") or "inline").lower()
    rows.insert(0,[btn("Add Button",f"p_btn_add:{d['id']}",emoji_key="5226945370684140473"),btn("Import Buttons",f"p_btn_import:{d['id']}",emoji_key="5436275698664759373")])
    rows.append([btn("Button Layout",f"p_button_format:{d['id']}",emoji_key="5436275698664759373")])
    rows.append([btn("Ephemeral Buttons" if mode=="ephemeral" else "Inline Buttons",
                     f"p_buttons_mode_toggle:{d['id']}",style="success" if mode=="ephemeral" else "primary")])
    rows.append([btn("Style",f"p_all_color:{d['id']}",emoji_key="5925001822572908226")])
    rows.append([btn("Back",f"p_open:{d['id']}",emoji_key="5469735272017043817",style="primary")])
    mode_label="Ephemeral" if mode=="ephemeral" else "Inline"
    page_text=_page_text("buttons_menu",**{"Button Rows":len(d.get("button_row_formats") or [1]),"Button Count":len(items)})+"\n\nMode: <b>"+mode_label+"</b>"
    if mode=="ephemeral":
        page_text+="\n\nTap a button on the post preview to see a private reply. Tap Ephemeral Buttons to switch to Inline."
    else:
        page_text+="\n\nPreview buttons open links or copy text directly. Tap Inline Buttons to switch to Ephemeral."
    return edit(chat_id,mid,page_text,rows)

def button_settings_menu(chat_id,mid,d,i):
    _button_state_sync(d);b=_button_get(d,i)
    if b is None:return buttons_menu(chat_id,mid,d)
    button_text=_button_rich_text_ui(b);kind=str(b.get("kind") or "callback")
    destination=("Copy: <code>"+_html_escape(str(b.get("copy_text") or "Not set"))+"</code>" if kind=="copy" else "Link: <code>"+_html_escape(str(b.get("url") or "Not set"))+"</code>" if kind=="url" else "Type: <code>Callback</code>")
    ref=f"i:{int(i)}";text="BUTTON SETTINGS\n━━━━━━━━━━━━━━━━━━\n\nText: "+button_text+"\n"+destination+"\nStyle: <code>"+_html_escape(str(b.get("style") or "normal"))+"</code>"
    rows=[[btn("Text",f"p_btn_text:{d['id']}:{ref}",emoji_key="5334673106202010226")],[btn("Link",f"p_btn_link:{d['id']}:{ref}",emoji_key="5375129357373165375"),btn("Copy",f"p_btn_copy:{d['id']}:{ref}",emoji_key="5377844313575150051")]]
    if str(d.get("buttons_mode") or "inline").lower()=="ephemeral":
        response=str(b.get("response_text") or "").strip()
        text+="\nEphemeral response: <code>"+_html_escape((response[:90] if response else "Not set"))+"</code>"
        response_format=str(b.get("response_format") or "plain").lower()
        rows.append([btn("Response",f"p_btn_response:{d['id']}:{ref}",emoji_key="5334673106202010226")])
        rows.append([btn("Response Format: "+response_format.upper(),f"p_btn_response_format:{d['id']}:{ref}",emoji_key="5436275698664759373")])
        replace_original=bool(b.get("replace_callback_query_message"))
        text+="\nReplace original message: <b>"+("ON" if replace_original else "OFF")+"</b>"
        rows.append([btn("Replace Original: "+("ON" if replace_original else "OFF"),f"p_btn_ephemeral_replace:{d['id']}:{ref}",emoji_key="5960714428394507968")])
    rows.extend([[btn("Style",f"p_btn_color:{d['id']}:{ref}",emoji_key="5431456208487716895")],[btn("Remove",f"p_btn_remove:{d['id']}:{ref}",style="danger",emoji_key="5465665476971471368")],[btn("Back",f"p_buttons:{d['id']}",emoji_key="5469735272017043817",style="primary")]])
    return edit(chat_id,mid,text,rows)


def post_button_emoji_picker(chat_id,mid,d,i,page=1):
    _button_state_sync(d);button=_button_get(d,i)
    if button is None:return buttons_menu(chat_id,mid,d)
    choices=_available_button_emojis();per_page=20;total_pages=max(1,(len(choices)+per_page-1)//per_page)
    try:page=int(page or 1)
    except (TypeError,ValueError):page=1
    page=max(1,min(page,total_pages));start=(page-1)*per_page;visible=choices[start:start+per_page];rows=[]
    if button.get("custom_emoji_id"):rows.append([btn("Remove Premium Emoji",f"p_be_clear:{d['id']}:i:{i}",emoji_key="5465665476971471368")])
    for eid,preview in visible:rows.append([btn(preview,f"p_be_set:{d['id']}:i:{i}:{eid}",emoji_key=eid)])
    nav=[]
    if page>1:nav.append(btn("Previous",f"p_be_pick:{d['id']}:i:{i}:{page-1}",emoji_key="5469735272017043817"))
    if page<total_pages:nav.append(btn("Next",f"p_be_pick:{d['id']}:i:{i}:{page+1}",emoji_key="5471978009449731768"))
    if nav:rows.append(nav)
    rows.append([btn("Back",f"p_btn_edit:{d['id']}:i:{i}",emoji_key="5469735272017043817")])
    text='<tg-emoji emoji-id="5874948844935974490">⭐️</tg-emoji> BUTTON PREMIUM EMOJI\n━━━━━━━━━━━━━━━━━━\n\nButton: '+_button_rich_text_ui(button)+' | Available: '+str(len(choices))+' | Page: '+str(page)+'/'+str(total_pages)+'\n\nSelect a Premium Emoji.'
    if not choices:text+="\n\nNo Emoji Pack available."
    return edit(chat_id,mid,text,rows)


def colour_menu(chat_id,mid,d):
    _button_state_sync(d);items=_button_items_get(d);rows=[]
    for i,item_data in enumerate(items):rows.append([btn(f"Button: {str(item_data.get('text') or 'Button')[:35]}",f"p_color_pick:{d['id']}:i:{i}",emoji_key="5431456208487716895")])
    rows.append([btn("Back",f"p_buttons:{d['id']}",emoji_key="5469735272017043817",style="primary")])
    return edit(chat_id,mid,_page_text("colour_menu"),rows)

def post_all_colour_menu(chat_id,mid,d):
    """Bulk colour picker for all buttons in the current post."""
    _button_state_sync(d)
    rows=[
        [btn("Green",f"p_all_color_set:{d['id']}:success",style="success",emoji_key="5206607081334906820")],
        [btn("Blue",f"p_all_color_set:{d['id']}:primary",style="primary",emoji_key="5879785854284599288")],
        [btn("Red",f"p_all_color_set:{d['id']}:danger",style="danger",emoji_key="5210952531676504517")],
        [btn("No Colour",f"p_all_color_set:{d['id']}:none",emoji_key="5240241223632954241")],
        [btn("Back",f"p_buttons:{d['id']}",emoji_key="5469735272017043817",style="primary")],
    ]
    return edit(chat_id,mid,"ALL BUTTON STYLE\n━━━━━━━━━━━━━━━━━━\n\nChoose once to change the style of every button in this post.",rows)


def colour_picker(chat_id,mid,d,i,back_cb=None):
    _button_state_sync(d);b=_button_get(d,i)
    if b is None:return buttons_menu(chat_id,mid,d)
    current=b.get("style") or "none";ref=f"i:{int(i)}"
    rows=[[btn("Green",f"p_color_set:{d['id']}:{ref}:success",style="success",emoji_key="5206607081334906820")],[btn("Blue",f"p_color_set:{d['id']}:{ref}:primary",style="primary",emoji_key="5879785854284599288")],[btn("Red",f"p_color_set:{d['id']}:{ref}:danger",style="danger",emoji_key="5210952531676504517")],[btn("No Colour",f"p_color_set:{d['id']}:{ref}:none",emoji_key="5240241223632954241")],[btn("Back",back_cb or f"p_color:{d['id']}",emoji_key="5469735272017043817",style="primary")]]
    return edit(chat_id,mid,_page_text("colour_picker",**{"Button Name":_button_rich_text_ui(b),"Current Style":current}),rows)

def _resolve_post_target(target,target_type):
    value=str(target or "").strip()
    if target_type=="user": return value if re.fullmatch(r"\d{1,20}",value) else None
    if target_type in {"chat","channel","group"}:
        if re.fullmatch(r"100\d{5,20}",value): return "-"+value
        if target_type=="group": return value if re.fullmatch(r"-\d{5,20}",value) else None
        return value if re.fullmatch(r"-100\d{5,20}",value) else None
    return None

_FIXED_POST_DESTINATION_ID = "-1003953020663"
_FIXED_POST_DESTINATION = {
    "type": "channel", "id": _FIXED_POST_DESTINATION_ID,
    "resolved": _FIXED_POST_DESTINATION_ID, "title": "Fixed Destination",
}


def _destination_targets(d):
    raw=d.get("targets"); out=[]
    if isinstance(raw,list):
        for item in raw:
            if not isinstance(item,dict): continue
            dtype=str(item.get("type") or ""); target=str(item.get("id") or "").strip()
            title=str(item.get("title") or item.get("name") or "").strip()
            # Preserve group validation: chat accepts channel IDs only, while
            # group destinations may use ordinary negative group IDs.
            resolved=_resolve_post_target(target,dtype if dtype in {"user","channel","group","chat"} else "")
            if resolved and not any(x["type"]==dtype and x["id"]==target for x in out):
                out.append({"type":dtype,"id":target,"resolved":resolved,"title":title})
    if not out:
        target=str(d.get("target") or "").strip(); dtype=str(d.get("target_type") or "")
        title=str(d.get("target_name") or "").strip()
        resolved=_resolve_post_target(target,dtype)
        if resolved:
            out.append({"type":"user" if dtype=="user" else ("group" if dtype=="group" else "channel"),"id":target,"resolved":resolved,"title":title})
    if d.get("edit_target"):
        return []
    extras = [item for item in out if not (item["type"] == "channel" and item["id"] == _FIXED_POST_DESTINATION_ID)]
    return [_FIXED_POST_DESTINATION] + extras[:25]


def _destination_sync_legacy(d,targets):
    if not d.get("edit_target"):
        extras = [
            item for item in (targets or [])
            if not (str(item.get("type") or "") == "channel" and str(item.get("id") or "") == _FIXED_POST_DESTINATION_ID)
        ]
        targets = [_FIXED_POST_DESTINATION] + extras[:25]
    else:
        targets = []
    d["targets"]=[
        {"type":x["type"],"id":x["id"],**({"title":str(x.get("title") or "").strip()} if str(x.get("title") or "").strip() else {})}
        for x in targets[:26]
    ]
    if targets:
        first=targets[0]
        d["target"]=str(first["id"])
        d["target_type"]="user" if first["type"]=="user" else "chat"
        d["target_name"]=str(first.get("title") or "")
    else:
        d["target"]=""; d["target_type"]=""; d["target_name"]=""
    d["target_link"]=""


def _ensure_fixed_post_destination(d):
    if not isinstance(d, dict) or d.get("edit_target"):
        return False
    before = (copy.deepcopy(d.get("targets")), d.get("target"), d.get("target_type"), d.get("target_name"))
    targets = _destination_targets(d)
    _destination_sync_legacy(d, targets)
    after = (d.get("targets"), d.get("target"), d.get("target_type"), d.get("target_name"))
    return before != after


def _destination_add(d,dtype,target,title=None):
    target=str(target or "").strip(); base_type="user" if dtype=="user" else ("group" if dtype=="group" else "channel")
    resolved=_resolve_post_target(target,"user" if base_type=="user" else "chat")
    if not resolved:return False,"Telegram returned an invalid destination ID."
    targets=_destination_targets(d)
    if any(x["type"]==base_type and x["id"]==target for x in targets):return False,"This destination is already added."
    if len(targets)>=26:return False,"A Post can have at most 25 destinations."
    targets.append({"type":base_type,"id":target,"resolved":resolved,"title":str(title or "").strip()})
    _destination_sync_legacy(d,targets); d["updated_at"]=time.time()
    return True,"Destination added."


def _forwarded_destination(msg):
    """Resolve a visible forwarded channel/group origin as a destination candidate."""
    origin=msg.get("forward_origin") or {}
    chat={}
    forced_type=""
    if origin.get("type")=="channel":
        chat=origin.get("chat") or {}
        forced_type="channel"
    elif origin.get("type")=="chat":
        chat=origin.get("sender_chat") or {}
        forced_type="group"
    if not chat:
        chat=msg.get("forward_from_chat") or {}
    chat_id=chat.get("id")
    raw_type=str(chat.get("type") or forced_type or "").lower()
    if raw_type=="channel":
        dtype="channel"
    elif raw_type in {"group","supergroup"} or (forced_type=="group" and chat_id is not None):
        dtype="group"
    else:
        return None
    try:
        chat_id=int(chat_id)
    except (TypeError,ValueError):
        return None
    if not chat_id:
        return None
    return {"id":str(chat_id),"type":dtype,"title":str(chat.get("title") or chat.get("username") or chat_id)}


def _telegram_bot_id():
    raw=str(BOT_TOKEN or "").split(":",1)[0]
    return int(raw) if raw.isdigit() else 0


def _destination_bot_is_admin(chat_id):
    bot_id=_telegram_bot_id()
    if not bot_id:
        return False,"The bot identity could not be verified. Please retry."
    result=tg("getChatMember",{"chat_id":chat_id,"user_id":bot_id})
    if not result.get("ok"):
        return False,str(result.get("description") or "Telegram could not verify the bot's permissions.")
    status=str((result.get("result") or {}).get("status") or "").lower()
    if status not in {"administrator","creator"}:
        return False,"The bot is not an administrator in this chat. Make the bot an admin, then select this destination again."
    return True,""


def _parse_channel_post_link(value):
    """Parse public and private Telegram channel post links into chat/message IDs."""
    text = str(value or "")
    match = re.search(r"(?:https?://)?(?:www\.)?t\.me/(?:c/(\d+)/(\d+)|([A-Za-z][A-Za-z0-9_]{3,})/(\d+))(?:\?[^\s]*)?", text, re.I)
    if not match:
        return None
    if match.group(1) and match.group(2):
        chat_id = int("-100" + match.group(1))
        message_id = int(match.group(2))
    else:
        chat_id = "@" + match.group(3)
        message_id = int(match.group(4))
    if message_id <= 0:
        return None
    return {"chat_id": chat_id, "message_id": message_id}


def _normalise_post_url(value):
    """Return a Telegram-supported absolute URL from common pasted URL forms."""
    raw = str(value or "").strip().strip("<>")
    raw = raw.rstrip(".,!?;:)]}。，；：！？")
    if not raw or len(raw) > 2048 or re.search(r"[\s<>]", raw):
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif re.match(r"^(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/", raw, re.I) or raw.lower().startswith("www."):
        raw = "https://" + raw
    elif not re.match(r"^(?:https?://|tg://)", raw, re.I):
        if not re.match(r"^(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d{1,5})?(?:[/?#][^\s<>]*)?$", raw):
            return ""
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme == "tg":
            return raw if parsed.netloc.lower() in {"resolve", "join", "addstickers", "addemoji", "user"} and (parsed.path or parsed.query) else ""
        if scheme not in {"http", "https"}:
            return ""
        host = parsed.hostname or ""
        if not host or "." not in host or host.startswith(".") or host.endswith("."):
            return ""
        if parsed.port is not None and not (1 <= parsed.port <= 65535):
            return ""
        return raw
    except (TypeError, ValueError):
        return ""


def _extract_post_url(value):
    """Extract and normalize a URL from input, ignoring surrounding text."""
    text = str(value or "")
    pattern = re.compile(
        r"""(?:https?://|tg://|//|www\.)[^\s<>\"']+"""
        r"""|(?<![@A-Za-z0-9_-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?::\d{1,5})?(?:[/?#][^\s<>\"']*)?""",
        re.I,
    )
    for match in pattern.finditer(text):
        normalized = _normalise_post_url(match.group(0))
        if normalized:
            return normalized
    return ""


def _edit_source_permission(chat_id):
    info=tg("getChat",{"chat_id":chat_id})
    if not info.get("ok"):
        return False,str(info.get("description") or "Telegram could not access the source chat.")
    chat=info.get("result") or {}
    if str(chat.get("type") or "").lower()!="channel":
        return False,"In-place editing supports channel posts. Other users' group messages cannot be edited by the bot."
    bot_id=_telegram_bot_id()
    if not bot_id:
        return False,"The bot identity could not be verified."
    member=tg("getChatMember",{"chat_id":chat_id,"user_id":bot_id})
    if not member.get("ok"):
        return False,str(member.get("description") or "Telegram could not verify source-channel permissions.")
    details=member.get("result") or {}
    status=str(details.get("status") or "").lower()
    if status not in {"administrator","creator"}:
        return False,"The bot must be an administrator in the source channel."
    if status!="creator" and not details.get("can_edit_messages"):
        return False,"The bot needs Edit Messages permission in the source channel."
    return True,""


def _destination_picker_error(uid,cid,picker,d,message):
    state=_session(uid)
    _delete_destination_picker_prompts(uid, state)
    state.pop("destination_picker",None)
    state.pop("destination_picker_requests",None)
    state.pop("active_destination_draft",None)
    state.pop("destination_keyboard_prompt",None)
    state.pop("destination_picker_previous_prompt",None)
    _set_session(uid,state)
    tg("sendMessage",{
        "chat_id":cid,
        "text":"⚠️ "+str(message or "Could not add this destination."),
        "reply_markup":{"remove_keyboard":True},
    })
    if d:
        panel_mid=int((picker or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)
        destination_menu(cid,panel_mid,d)
    else:
        _clear_session(uid)
    return False


def destination_menu(chat_id,mid,d,show_picker=True,notice=""):
    # A missing explicit message ID must never create a replacement panel.
    # Resolve the current panel ID for indirect returns such as Publish with
    # no destination configured.
    if not mid:
        active=_active_panel_for_chat(chat_id)
        if active and int(active[0])==int(d.get("created_by") or 0):
            mid=int(active[1])
    _destination_resolve_names(d)
    targets=_destination_targets(d)
    if targets:
        summary="\n".join(
            f"{i}. {_html_escape(_destination_display_name({'target_type':'user' if x['type']=='user' else 'chat','target':x['id'],'target_name':x.get('title') or ''}))} ({x['type'].title()})"
            for i,x in enumerate(targets,1)
        )
    else: summary="No destinations set. Add at least one destination before publishing."
    text="<b><u>DESTINATION</u></b>\n\n"+summary
    # The chat panel contains only added destinations/removal actions.
    rows=[]
    for index,item in enumerate(targets):
        if item["type"]=="channel" and str(item["id"])==_FIXED_POST_DESTINATION_ID:
            continue
        rows.append([btn(f"Remove • {_destination_display_name({'target_type':'user' if item['type']=='user' else 'chat','target':item['id'],'target_name':item.get('title') or ''})}",f"p_dest_remove:{d['id']}:{index}")])
    result=edit(chat_id,mid,text,rows)
    if not show_picker:
        return result
    # Request buttons open Telegram's native picker directly on the first tap.
    uid=int(d.get("created_by") or 0)
    state=_session(uid)
    previous_prompt=state.get("destination_keyboard_prompt") or {}
    same_draft = str(previous_prompt.get("pid") or "") == str(d["id"])
    previous_requests = state.get("destination_picker_requests") or {}
    if same_draft and previous_requests:
        ids = [int(key) for key, value in previous_requests.items() if str(value.get("pid") or "") == str(d["id"])]
        by_type = {str(value.get("type") or ""): int(value.get("request_id") or key) for key, value in previous_requests.items() if str(value.get("pid") or "") == str(d["id"])}
    else:
        channel_id=int(time.time()*1000)%2000000000
        group_id=(channel_id+1)%2000000000
        user_id=(channel_id+2)%2000000000
        by_type={"channel":channel_id,"group":group_id,"user":user_id}
    channel_id, group_id, user_id = by_type["channel"], by_type["group"], by_type["user"]
    request_map={}
    request_map[str(channel_id)]={"request_id":channel_id,"pid":str(d["id"]),"type":"channel","panel_mid":int(mid or 0),"chat_id":int(chat_id)}
    request_map[str(group_id)]={"request_id":group_id,"pid":str(d["id"]),"type":"group","panel_mid":int(mid or 0),"chat_id":int(chat_id)}
    request_map[str(user_id)]={"request_id":user_id,"pid":str(d["id"]),"type":"user","panel_mid":int(mid or 0),"chat_id":int(chat_id)}
    state["destination_picker_requests"]=request_map
    state["active_destination_draft"]=str(d["id"])
    _set_session(uid,state)
    keyboard={"keyboard":[
        [{"text":"Channel","request_chat":{"request_id":channel_id,"chat_is_channel":True,"user_administrator_rights":{"can_manage_chat":True},"bot_is_member":True,"request_title":True,"request_username":True}},
         {"text":"Group","request_chat":{"request_id":group_id,"chat_is_channel":False,"user_administrator_rights":{"can_manage_chat":True},"bot_is_member":True,"request_title":True,"request_username":True}}],
        [{"text":"User","request_users":{"request_id":user_id,"user_is_bot":False,"max_quantity":1,"request_name":True,"request_username":True}},
         {"text":"Back"}]
    ],"resize_keyboard":True,"one_time_keyboard":False}
    prompt_text=("Destination added: "+str(notice)+"\n\n" if notice else "")+"Select a destination below, or forward a message from the channel/group you want to use."
    old_prompt_id=int(previous_prompt.get("message_id") or 0) if same_draft else 0
    if old_prompt_id:
        prompt_text=PICKER_TEXT
        prompt=tg("editMessageText",{"chat_id":int(previous_prompt.get("chat_id") or chat_id),"message_id":old_prompt_id,"text":prompt_text,"parse_mode":"HTML"})
        if not prompt.get("ok") and "message is not modified" not in str(prompt.get("description") or "").lower():
            print(f"DESTINATION PICKER PROMPT EDIT ERROR uid={uid} mid={old_prompt_id}: {prompt}",flush=True)
            prompt=tg("sendMessage",{"chat_id":chat_id,"text":prompt_text,"reply_markup":keyboard})
            if prompt.get("ok"):
                try: tg("deleteMessage",{"chat_id":int(previous_prompt.get("chat_id") or chat_id),"message_id":old_prompt_id})
                except Exception: pass
    else:
        prompt=tg("sendMessage",{"chat_id":chat_id,"text":prompt_text,"reply_markup":keyboard})
    if prompt.get("ok"):
        state=_session(uid)
        state["destination_keyboard_prompt"]={"chat_id":int(chat_id),"message_id":int((prompt.get("result") or {}).get("message_id") or old_prompt_id),"pid":str(d["id"])}
        _set_session(uid,state)
    return result

def _start_destination_picker(uid,cid,pid,dtype,panel_mid):
    if dtype not in {"channel","group","user"}: return False
    d=draft_load(str(pid),uid)
    if not d: return False
    if len(_destination_targets(d))>=26:
        send(cid,"This Post already has 25 destinations. Remove one before adding another.")
        return False
    request_id=int(time.time()*1000)%2000000000
    state=_session(uid)
    previous_prompt = state.get("destination_keyboard_prompt") or {}
    state["destination_picker"]={"pid":str(pid),"type":dtype,"request_id":request_id,"panel_mid":panel_mid,"chat_id":cid}
    state["destination_picker_previous_prompt"] = previous_prompt
    state["active_destination_draft"]=str(pid)
    _set_session(uid,state)
    if dtype=="user":
        request_button={"text":"Select User","request_users":{"request_id":request_id,"user_is_bot":False,"max_quantity":1,"request_name":True,"request_username":True}}
    else:
        request_button={"text":"Select "+dtype.title(),"request_chat":{"request_id":request_id,"chat_is_channel":dtype=="channel","user_administrator_rights":{"can_manage_chat":True},"bot_is_member":True,"request_title":True,"request_username":True}}
    prompt = tg("sendMessage",{"chat_id":cid,"text":"Select a "+dtype.title()+" where the bot can post.","reply_markup":{"keyboard":[[request_button],[{"text":"Cancel"}]],"resize_keyboard":True,"one_time_keyboard":False}})
    if prompt.get("ok"):
        previous_mid = int(previous_prompt.get("message_id") or 0)
        if previous_mid:
            tg("deleteMessage", {
                "chat_id": int(previous_prompt.get("chat_id") or cid),
                "message_id": previous_mid,
            })
        state["destination_keyboard_prompt"] = {
            "chat_id": int(cid),
            "message_id": int((prompt.get("result") or {}).get("message_id") or 0),
            "pid": str(pid),
        }
        state["destination_picker_previous_prompt"] = {}
        _set_session(uid, state)
    return True


def _delete_destination_picker_prompts(uid, state):
    prompt = state.get("destination_keyboard_prompt") or {}
    previous = state.get("destination_picker_previous_prompt") or {}
    for item in (prompt, previous):
        message_id = int(item.get("message_id") or 0)
        if message_id:
            tg("deleteMessage", {
                "chat_id": int(item.get("chat_id") or uid),
                "message_id": message_id,
            })

def _preview_keyboard(rows, button_format=None):
    out=copy.deepcopy(build_published_keyboard(rows, button_format))
    for row in out:
        for button in row:
            if "callback_data" in button: button["callback_data"]="preview_noop"
    return out

def preview(uid,chat_id,d,mid=None):
    _button_state_sync(d)
    _builder_preview_refresh(uid,chat_id,d)
    return builder(chat_id,mid,d)

def _button_custom_emoji_ids(button):
    """Return the authoritative ordered Premium Emoji ID list for a Button."""
    button = button if isinstance(button, dict) else {}
    ids = button.get("custom_emoji_ids")
    if isinstance(ids, list):
        # Preserve repeated IDs: the same Premium Emoji can occur more than once.
        return [str(value).strip() for value in ids if str(value or "").strip().isdigit()]
    rich_text = button.get("rich_text")
    if isinstance(rich_text, list):
        recovered = []
        for part in rich_text:
            if isinstance(part, dict) and part.get("type") == "custom_emoji":
                value = str(part.get("custom_emoji_id") or "").strip()
                if value.isdigit():
                    recovered.append(value)
        if recovered:
            return recovered
    value = str(button.get("custom_emoji_id") or "").strip()
    return [value] if value.isdigit() else []


def _rich_custom_emoji_fallbacks():
    """Resolve each Premium ID to Telegram's own valid fallback emoji.
    
    RichMessage validates the alternative_text against the custom emoji. Using
    a generic fallback (for example ⭐️) can therefore make the whole Rich
    message fail with RICH_MESSAGE_EMOJI_INVALID. getCustomEmojiStickers is
    authoritative for the ID -> emoji mapping.
    """
    lookup = {}
    try:
        ids = []
        # RichMessage can contain Premium Emojis from the Post Title as well
        # as Button text. Resolve every saved/imported ID, not only button IDs.
        for eid, _fallback in _available_button_emojis():
            eid = str(eid).strip()
            if eid.isdigit() and eid not in ids:
                ids.append(eid)
        try:
            for pack in _emoji_packs().values():
                if not isinstance(pack, dict):
                    continue
                for item in pack.get("emojis") or []:
                    if not isinstance(item, dict):
                        continue
                    eid = str(item.get("custom_emoji_id") or "").strip()
                    if eid.isdigit() and eid not in ids:
                        ids.append(eid)
        except Exception as exc:
            print(f"RICH EMOJI PACK LOOKUP ERROR: {exc}", flush=True)
        if not ids:
            return lookup
        for offset in range(0, len(ids), 100):
            chunk = ids[offset:offset + 100]
            result = tg("getCustomEmojiStickers", {"custom_emoji_ids": chunk})
            if not result.get("ok"):
                continue
            for sticker in result.get("result") or []:
                if not isinstance(sticker, dict):
                    continue
                eid = str(sticker.get("custom_emoji_id") or "").strip()
                emoji = str(sticker.get("emoji") or "").strip()
                if eid.isdigit() and emoji:
                    lookup[eid] = emoji
    except Exception as exc:
        print(f"RICH BUTTON EMOJI LOOKUP ERROR: {exc}", flush=True)
    return lookup


def _rich_button_text(button, lookup=None):
    # Button labels are user content, not navigation UI: preserve the exact
    # text/case/font entered or imported by the user.
    button=button if isinstance(button,dict) else {}
    text=str(button.get("text") or "").strip()[:64]
    text=re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>","",text,flags=re.I|re.S)
    text=re.sub(r"(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF]|[\uFE0F\u200D\u20E3])","",text)
    return re.sub(r"\s+"," ",text).strip() or "Button"

def _button_rich_text_ui(button):
    button=button if isinstance(button,dict) else {}
    text=str(button.get("text") or "").strip()[:64]
    text=re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>","",text,flags=re.I|re.S)
    text=re.sub(r"(?:[\U0001F000-\U0001FAFF]|[\u2600-\u27BF]|[\u2B00-\u2BFF]|[\uFE0F\u200D\u20E3])","",text)
    return _html_escape(re.sub(r"\s+"," ",text).strip() or "—")

def _rich_button(button, lookup=None):
    """Convert one stored Post Button into a RichMessageButton."""
    button = button or {}
    out = {"text": _rich_button_text(button, lookup)}
    kind = str(button.get("kind") or "callback")
    if kind == "copy":
        value = str(button.get("copy_text") or "").strip()
        if 1 <= len(value) <= 256:
            out["copy_text"] = {"text": value}
        else:
            return None
    elif kind == "callback":
        data = str(button.get("data") or "")
        if not data or len(data.encode("utf-8")) > 64:
            return None
        out["callback_data"] = data
    else:
        url = str(button.get("url") or "")
        if not _normalise_post_url(url):
            return None
        out["url"] = _normalise_post_url(url)

    if button.get("style") in {"success", "primary", "danger"}:
        out["style"] = button["style"]
    return out

def _button_needs_rich(button):
    ids = _button_custom_emoji_ids(button)
    if not ids:
        return False
    if len(ids) != 1:
        return True
    stored = button.get("rich_text")
    if isinstance(stored, list):
        if not stored or not (isinstance(stored[0], dict) and str(stored[0].get("custom_emoji_id") or "") == ids[0]):
            return True
        if any(isinstance(part, dict) for part in stored[1:]):
            return True
    return False


def _rich_attr_escape(value):
    import html
    return html.escape(str(value),quote=True)


def _rich_buttons_html(d,preview=False):
    rows=[list(row or []) for row in (_button_state_sync(d) or [])]
    all_items=_button_items_get(d);rendered_count=sum(len(row) for row in rows)
    for item in all_items[rendered_count:]:
        if isinstance(item,dict):rows.append([item])
    rendered=[]
    for row in rows:
        buttons=[]
        for item in row:
            if not isinstance(item,dict):continue
            label=str(item.get("text") or "Button").strip()
            if not label:continue
            kind=str(item.get("kind") or "callback").lower();style=str(item.get("style") or "");attrs=[]
            if kind=="url":
                value=_normalise_post_url(item.get("url") or "")
                if not value:continue
                attrs.extend(['type="url"','url="'+_rich_attr_escape(value)+'"'])
            elif kind=="copy":
                value=str(item.get("copy_text") or "").strip()
                if not 1<=len(value)<=256:continue
                attrs.extend(['type="copy_text"','text="'+_rich_attr_escape(value)+'"'])
            elif kind=="disabled":attrs.append('type="disabled"')
            elif kind=="callback":
                value="preview_noop" if preview else str(item.get("data") or "noop").strip()
                if not 1<=len(value.encode("utf-8"))<=64:continue
                attrs.extend(['type="callback_data"','data="'+_rich_attr_escape(value)+'"'])
            else:continue
            if style in {"primary","success","danger"} or (style=="link" and kind=="callback"):attrs.append('style="'+style+'"')
            buttons.append("<tg-button "+" ".join(attrs)+">"+_html_escape(label)+"</tg-button>")
        for start in range(0,len(buttons),8):
            chunk=buttons[start:start+8]
            if chunk:rendered.append('<tg-button-row align="left">'+"".join(chunk)+"</tg-button-row>")
    return "\n".join(rendered)

def _embed_block(url):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r'[\s<>"\\\x00-\x1f]', url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return ""
        _ = parsed.port
    except ValueError:
        return ""
    src = html_lib.escape(url, quote=True)
    if parsed.path.lower().endswith((".mp4", ".webm", ".mov", ".gif", ".m4v")):
        return f'<video src="{src}"></video>'
    return f'<img src="{src}"/>'


def _embedded_title(d, middle=""):
    from aiogram.types import MessageEntity
    from aiogram.utils.text_decorations import html_decoration
    title = str(d.get("title") or "")
    if not title:
        return ""
    source = _valid_entities(title, d.get("title_entities"))
    def paragraph(start, end):
        # Split formatting at the insertion point using Telegram UTF-16 offsets.
        left, right = _utf16_length(title[:start]), _utf16_length(title[:end])
        entities = []
        for entity in source:
            lo, hi = max(left, entity["offset"]), min(right, entity["offset"] + entity["length"])
            if hi > lo:
                entities.append(MessageEntity.model_validate(dict(entity, offset=lo-left, length=hi-lo)))
        return "<p>" + html_decoration.unparse(title[start:end], entities).replace("\n", "<br/>") + "</p>"
    if middle:
        cut = [m.start() for m in re.finditer("\n", title)][d["embed_position"] - 1]
        return paragraph(0, cut) + middle + paragraph(cut+1, len(title))
    return paragraph(0, len(title))



def _rich_post_payload(d,chat_id,preview=False,count_value=None):
    fmt=str(d.get("rich_title_format") or "").lower();content=str(d.get("rich_title_content") or "")
    title_html=str(d.get("rich_title_title_html") or "").strip();title=str(d.get("title") or "").strip()
    mode=str(d.get("buttons_mode") or "inline").lower();_button_state_sync(d)
    if _link_embed(d):
        return None
    embed = _embed_block(d.get("embed_url"))
    position = d.get("embed_position", "bottom")
    if d.get("embed_url") and not embed:
        return None
    if embed and fmt not in {"html","markdown"}:
        middle = isinstance(position, int) and 0 < position <= str(d.get("title") or "").count("\n")
        fmt, content, title, title_html = "html", _embedded_title(d, embed if middle else ""), "", ""
        if middle:
            embed = ""

    rich_buttons=mode=="rich" and bool(_button_items_get(d))
    if fmt not in {"html","markdown"} and not rich_buttons:return None
    if (not content.strip() and not title and not title_html and not rich_buttons and not embed) or _media_items_get(d) or bool((d.get("edit_target") or {}).get("has_media")):return None
    if rich_buttons:
        embedded_buttons=_rich_buttons_html(d,preview=preview)
        if not embedded_buttons:return None
        keyboard=[]
        if fmt not in {"html","markdown"}:fmt="html"
    elif mode=="ephemeral":
        keyboard=_build_ephemeral_keyboard([list(row or []) for row in (d.get("buttons") or [])],preview=preview)
        if keyboard is None:return None
    else:keyboard=build_published_keyboard([list(row or []) for row in (d.get("buttons") or [])],d.get("button_format"))
    heading="<h1>"+title_html+"</h1>" if title_html else ("<h1>"+_html_escape(title)+"</h1>" if title else "")
    if heading:content=heading+content
    count_template=_post_count_template(d)
    if count_value is None:count_value=_post_count_next_value(count_template,d.get("title_count") or 0)
    if count_value is not None:content,_=_replace_post_count(content,[],count_value)
    if embed:
        if d.get("embed_style") == "link":
            embed += '<p><a href="' + html_lib.escape(d["embed_url"], quote=True) + '">Open media</a></p>'
        content = (embed + "\n\n" + content).rstrip() if position == "top" else (content + "\n\n" + embed).lstrip()
    if rich_buttons:content=content+"\n"+embedded_buttons
    if len(content.encode("utf-8"))>32768 or fmt not in {"html","markdown"}:return None
    rich_message={"html":content} if fmt=="html" else {"markdown":content}
    used_media_ids=set(re.findall(r"tg://(?:photo|video|document|audio)\?id=([A-Za-z0-9_-]{1,64})",content))
    rich_media=[]
    for item in (d.get("rich_media") or []):
        if not isinstance(item,dict):continue
        media_id=str(item.get("id") or "");media_type=str(item.get("type") or "");file_id=str(item.get("file_id") or "")
        if media_id in used_media_ids and file_id and media_type in {"photo","video","animation","audio","document"}:
            rich_media.append({"id":media_id,"media":{"type":media_type,"media":file_id}})
    if rich_media:rich_message["media"]=rich_media
    if d.get("rich_is_rtl"):rich_message["is_rtl"]=True
    payload={"chat_id":chat_id,"rich_message":rich_message}
    if keyboard:payload["reply_markup"]=kb(keyboard) if mode=="ephemeral" else {"inline_keyboard":keyboard}
    return "sendRichMessage",payload

def _post_count_template(d):
    if str(d.get("rich_title_format") or "").lower() in {"html","markdown"}:
        return "\n".join((str(d.get("title") or ""),str(d.get("rich_title_title_html") or ""),str(d.get("rich_title_content") or "")))
    return str(d.get("title") or "")


def _post_count_pattern():
    # Keep the main post builder aligned with /change and /anime.
    # "full" adds the complete styled Episode label without changing count math.
    return re.compile(r"\{\s*(full\s*)?(\d+)?\s*count(?:\s*[xX]\s*(\d+))?\s*\}", re.I)


def _post_count_token(text):
    # Return None only when there is no count variable; the stored count is an ordinal.
    return 0 if _post_count_pattern().search(str(text or "")) else None


def _post_count_step(text):
    # Kept for compatibility with existing callers; each token now owns its step.
    match=_post_count_pattern().search(str(text or ""))
    return int(match.group(3) or 1) if match else 1


def _post_count_next_value(text, current_count):
    if _post_count_token(text) is None:
        return None
    # Store message ordinal, not the rendered value of the first token.
    return max(0, int(current_count or 0)) + 1


def _replace_post_count(text, entities, count):
    text=str(text or "")
    matches=list(_post_count_pattern().finditer(text))
    if not matches:
        return text,[dict(e) for e in (entities or [])]
    ordinal=max(1,int(count or 1))
    out=[]; cursor=0; replacements=[]
    for match in matches:
        full, token, multiplier=bool(match.group(1)), match.group(2), int(match.group(3) or 1)
        if token is None:
            start, width=multiplier, 0
        elif token == "0":
            start, width=1, 2
        else:
            start, width=max(1,int(token)), (len(token) if token.startswith("0") else 0)
        value_number=start+(ordinal-1)*multiplier
        value=f"{value_number:0{width}d}" if width else str(value_number)
        if full:
            value = "𝐄ᴘɪsᴏᴅᴇ: " + value
        replacements.append((match,value))
        out.extend((text[cursor:match.start()],value)); cursor=match.end()
    out.append(text[cursor:])
    def u16(index): return len(text[:index].encode("utf-16-le"))//2
    def u16len(value): return len(value.encode("utf-16-le"))//2
    def mapped(offset,end=False):
        delta=0
        for match,value in replacements:
            a,b=u16(match.start()),u16(match.end())
            new_len=u16len(value)
            if offset<=a: break
            if offset<b: return a+delta+(new_len if end else 0)
            delta+=new_len-(b-a)
        return offset+delta
    adjusted=[]
    for entity in entities or []:
        item=dict(entity)
        try:
            start=int(item.get("offset") or 0); end=start+int(item.get("length") or 0)
        except (TypeError,ValueError): continue
        new_start,new_end=mapped(start),mapped(end,True)
        item["offset"]=max(0,new_start); item["length"]=max(0,new_end-new_start)
        adjusted.append(item)
    return "".join(out),adjusted


def _rich_requested(d):
    fmt=str(d.get("rich_title_format") or "").lower();mode=str(d.get("buttons_mode") or "inline").lower()
    return (bool(d.get("embed_url")) and not _link_embed(d)) or fmt in {"html","markdown"} or (mode=="rich" and bool(_button_items_get(d)))


def publish_payload(d, chat_id=None, count_value=None, preview=False):
    rich_payload = _rich_post_payload(d,chat_id,preview=preview,count_value=count_value)
    if rich_payload is not None:return rich_payload
    if _rich_requested(d):return None
    title = str(d.get("title") or "").strip()
    entities = _entity_payload(d.get("title_entities") or [])
    # Never leave a count variable visible in Preview or a published post,
    # even when this helper is called without an explicit count_value.
    count_template=_post_count_template(d)
    if count_value is None and _post_count_token(count_template) is not None:
        count_value = _post_count_next_value(count_template, d.get("title_count") or 0)
    if count_value is not None:
        title, entities = _replace_post_count(title, entities, count_value)
    # Final safety net for malformed/legacy count tokens in outgoing content.
    title = re.sub(r"\{\s*(?:full\s*)?\d*\s*count(?:\s*[xX]\s*\d+)?\s*\}", str(max(1, int(count_value or 1))), title, flags=re.I)
    media_items = _media_items_get(d)
    media = d.get("media") or (media_items[0] if media_items else None)
    # Keep the draft's Row state synchronized immediately before both Preview
    # and delivery payload generation. This prevents a newly added Button from
    # disappearing from Preview because an older buttons[] snapshot was used.
    _button_state_sync(d)
    # Render every added Button in Preview/delivery. Buttons that are not yet
    # assigned to an explicitly configured Row remain as temporary 1-button
    # rows, so a newly-added Button can never disappear from Preview. Once the
    # user selects a Row Format, _button_state_sync() assigns it to that layout.
    render_rows = [list(row or []) for row in (d.get("buttons") or [])]
    rendered_count = sum(len(row) for row in render_rows)
    all_items = _button_items_get(d)
    for item in all_items[rendered_count:]:
        if isinstance(item, dict):
            render_rows.append([copy.deepcopy(item)])
    mode=str(d.get("buttons_mode") or "inline").lower()
    if mode=="ephemeral":
        markup=_build_ephemeral_keyboard(render_rows,preview=preview)
        if markup is None:return None
    else:
        markup=build_published_keyboard(render_rows, d.get("button_format"))
    if media:
        layout = _media_layout(d)
        # Telegram albums support up to 10 items per group. Keep every item in
        # the Draft; Preview/Delivery batch them when there are more than 10.
        can_album = len(media_items) > 1 and layout in {"auto","album"} and all(
            str(x.get("type") or "") in {"photo","video"} and x.get("file_id") for x in media_items
        )
        if can_album and not markup:
            group = media_items[:10]
            album = []
            for idx, item in enumerate(group):
                entry={"type":str(item["type"]),"media":str(item["file_id"])}
                if idx == 0 and title:
                    entry["caption"]=title[:1024]
                    valid=_valid_entities(title[:1024],entities)
                    if valid: entry["caption_entities"]=valid
                album.append(entry)
            return "sendMediaGroup", {"chat_id":chat_id,"media":album}
        if len(media_items) > 1 and markup:
            sequence=[]
            for idx,item in enumerate(media_items):
                typ=str(item.get("type") or "")
                field={"photo":"photo","video":"video","animation":"animation","audio":"audio","voice":"voice","document":"document"}.get(typ)
                if not field or not item.get("file_id"): continue
                entry={"method":{"photo":"sendPhoto","video":"sendVideo","animation":"sendAnimation","audio":"sendAudio","voice":"sendVoice","document":"sendDocument"}[typ],"media":str(item["file_id"])}
                if idx==0 and title:
                    entry["caption"]=title[:1024]
                    valid=_valid_entities(title[:1024],entities)
                    if valid: entry["caption_entities"]=valid
                if idx==0: entry["reply_markup"]=kb(markup)
                sequence.append(entry)
            if sequence: return "sendMediaSequence", {"chat_id":chat_id,"items":sequence}
        typ = str(media.get("type") or "")
        field = {"photo":"photo","video":"video","animation":"animation","audio":"audio","voice":"voice","document":"document"}.get(typ)
        cover_file_id = str(d.get("edit_cover_file_id") or d.get("cover_file_id") or d.get("edit_original_cover_file_id") or "")
        is_video_document = typ == "document" and str(media.get("mime_type") or "").lower().startswith("video/") and bool(cover_file_id)
        if is_video_document:
            typ = "video"
            field = "video"
        if not field or not media.get("file_id"):
            return None
        caption = title[:1024]
        data = {field: media["file_id"], "caption": caption}
        if typ == "video" and cover_file_id:
            data["cover"] = cover_file_id
        valid = _valid_entities(caption, entities)
        if valid: data["caption_entities"] = valid
        if markup: data["reply_markup"] = kb(markup)
        return {"photo":"sendPhoto","video":"sendVideo","animation":"sendAnimation","audio":"sendAudio","voice":"sendVoice","document":"sendDocument"}[typ], {**data, "chat_id": chat_id}
    if _link_embed(d):
        if not _embed_block(d["embed_url"]):
            return None
        title = title or d["embed_url"]
    if not title:
        return None
    body = title[:4096]
    data = {"chat_id": chat_id, "text": body}
    valid = _valid_entities(body, entities)
    if valid:
        data["entities"] = valid
    if _link_embed(d):
        data["link_preview_options"] = {"url": d["embed_url"], ("prefer_small_media" if d.get("embed_size")=="small" else "prefer_large_media"): True,
                                        "show_above_text": d.get("embed_position") == "top"}
    if markup:
        data["reply_markup"] = kb(markup)
    return "sendMessage", data


# Preview actions are short-lived and never persisted as published buttons.
_EP_PREVIEWS = {}
_EP_LOCK = threading.Lock()
_EP_SALT = uuid.uuid4().bytes


def _preview_action(button):
    encoded = json.dumps(button, sort_keys=True, default=str).encode()
    token = "preview_" + hashlib.sha256(_EP_SALT + encoded).hexdigest()[:32]
    with _EP_LOCK:
        _EP_PREVIEWS.pop(token, None)
        _EP_PREVIEWS[token] = copy.deepcopy(button)
        if len(_EP_PREVIEWS) > 2048:
            _EP_PREVIEWS.pop(next(iter(_EP_PREVIEWS)))
    return token



def _ephemeral_button_action_store(token,button):
    if not supabase:
        return False
    try:
        saved={key:copy.deepcopy(button.get(key)) for key in ("text","kind","url","copy_text","data","response_text","response_format","replace_callback_query_message","style","custom_emoji_id","custom_emoji_ids") if key in button}
        supabase.raw_db["b2_ephemeral_button_actions"].update_one(
            {"_id":str(token)},
            {"$set":{"token":str(token),"button":saved,"created_at":datetime.now(timezone.utc)}},
            upsert=True,
        )
        return True
    except Exception as exc:
        print(f"EPHEMERAL BUTTON STORE ERROR: {type(exc).__name__}",flush=True)
        return False


def _ephemeral_button_action_load(token):
    if token.startswith("preview_"):
        with _EP_LOCK:
            return copy.deepcopy(_EP_PREVIEWS.get(token))
    if not supabase:
        return None
    try:
        record=supabase.raw_db["b2_ephemeral_button_actions"].find_one({"_id":str(token)})
        button=record.get("button") if isinstance(record,dict) else None
        return copy.deepcopy(button) if isinstance(button,dict) else None
    except Exception as exc:
        print(f"EPHEMERAL BUTTON LOAD ERROR: {type(exc).__name__}",flush=True)
        return None


def _build_ephemeral_keyboard(rows,preview=False):
    """Build public callback triggers whose replies are private ephemeral messages."""
    out=[]
    for row in rows or []:
        clean=[]
        for button in row or []:
            if not isinstance(button,dict) or not button.get("text"):
                continue
            label=str(button.get("text") or "Button")[:64]
            if preview:
                callback_data="ep:"+_preview_action(button)
            else:
                token=uuid.uuid4().hex[:24]
                if not _ephemeral_button_action_store(token,button):
                    return None
                callback_data="ep:"+token
            item={"text":label,"callback_data":callback_data,"_preserve_button_content":True}
            ids=_button_custom_emoji_ids(button)
            if ids and str(ids[0]).isdigit():
                item["icon_custom_emoji_id"]=str(ids[0])
            if button.get("style") in {"success","primary","danger"}:
                item["style"]=button["style"]
            clean.append(item)
        if clean:
            out.append(clean)
    return out


def _handle_ephemeral_button_callback(cq):
    callback_id=str(cq.get("id") or "")
    token=str(cq.get("data") or "")[3:]
    message=cq.get("message") or {}
    chat=message.get("chat") or {}
    chat_id=chat.get("id")
    chat_type=str(chat.get("type") or "")
    if chat.get("is_direct_messages") or chat_type not in {"group","supergroup","private","channel"}:
        answer(callback_id,"Ephemeral buttons are unavailable in channel direct messages.",True)
        return
    button=_ephemeral_button_action_load(token)
    if not button:
        answer(callback_id,"This button is no longer available.",True)
        return
    label=str(button.get("text") or "Continue")[:64]
    kind=str(button.get("kind") or "callback").lower()
    custom_response=str(button.get("response_text") or "").strip()[:4096]
    response=custom_response
    response_format=str(button.get("response_format") or "plain").lower()
    markup=[]
    if kind=="url":
        url=str(button.get("url") or "").strip()
        if _normalise_post_url(url):
            response=response or "Open the link below."
            markup=[[{"text":label,"url":url[:2048]}]]
    elif kind=="copy":
        value=str(button.get("copy_text") or "").strip()
        if 1<=len(value)<=256:
            response=response or "Copy the text below."
            markup=[[{"text":label,"copy_text":{"text":value}}]]
    else:
        response=response or ("You selected: "+label)
    ephemeral_parameters={"callback_query_id":callback_id}
    actor = (cq.get("from") or {}).get("id")
    if chat_type == "channel" and actor and not button.get("replace_callback_query_message"):
        ephemeral_parameters["receiver_user_id"] = int(actor)
    if button.get("replace_callback_query_message"):
        ephemeral_parameters["replace_callback_query_message"]=True
    if response_format in {"html","markdown"}:
        if custom_response:
            rich_content=custom_response
        elif kind=="url":
            rich_content="<p>Open the link below.</p>" if response_format=="html" else "Open the link below."
        elif kind=="copy":
            rich_content="<p>Copy the text below.</p>" if response_format=="html" else "Copy the text below."
        else:
            rich_content="<p>You selected: "+_html_escape(label)+"</p>" if response_format=="html" else "You selected: "+label
        payload={"chat_id":chat_id,"rich_message":{response_format:rich_content},"ephemeral_message_parameters":ephemeral_parameters}
        method="sendRichMessage"
    else:
        payload={"chat_id":chat_id,"text":response or ("Open the link below." if kind=="url" else "Copy the text below." if kind=="copy" else "You selected: "+label),"ephemeral_message_parameters":ephemeral_parameters}
        method="sendMessage"
    if markup:
        payload["reply_markup"]={"inline_keyboard":markup}
    try:
        result=_content_tg(method,payload)
        if result.get("error_code")==400 and "receiver_user_id" in ephemeral_parameters:
            # A forwarded post can be in a channel the bot has not joined.
            payload=dict(payload,ephemeral_message_parameters={"callback_query_id":callback_id})
            result=_content_tg(method,payload)
    except Exception:
        result={"ok":False}
    if result.get("ok"):
        if chat_type=="channel":
            print("EPHEMERAL CHANNEL ACCEPTED explicit_receiver=" + str("receiver_user_id" in payload["ephemeral_message_parameters"]),flush=True)
            # Some channel clients acknowledge the callback but hide the ephemeral bubble.
            # Only the tapper sees this alert. Keep long or formatted actions in the bubble.
            summary = custom_response if response_format=="plain" else ""
            if markup and kind=="url":
                summary = (summary + "\n" + url).strip()
            elif markup and kind=="copy":
                summary = (summary + "\n" + value).strip()
            elif not custom_response:
                summary = response
            if not summary or len(summary.encode("utf-16-le")) > 400:
                summary = "Private reply for " + label + ". If hidden, try Telegram mobile."
            answer(callback_id,summary,True)
        else:
            answer(callback_id)
    else:
        answer(callback_id, "Private reply unavailable. Please try again.", True)
        print("EPHEMERAL BUTTON SEND ERROR", flush=True)


def build_published_keyboard(rows,button_format=None):
    # Standard keyboards are used only for buttons without positional Premium
    # Emoji content. Never synthesize Unicode fallbacks from Premium IDs.
    out=[]
    for row in (rows or []):
        clean=[]
        for b in row or []:
            if not isinstance(b,dict) or not b.get("text"):continue
            # Button text is user-authored content. Keep exact case and font.
            raw=str(b["text"])[:64]
            x={"text":raw,"_preserve_button_content":True}
            kind=str(b.get("kind") or "callback")
            if kind=="copy":
                value=str(b.get("copy_text") or "").strip()
                if not 1<=len(value)<=256:continue
                x["copy_text"]={"text":value}
            elif kind=="callback":
                data=str(b.get("data") or "")
                if not data or len(data.encode("utf-8"))>64:continue
                x["callback_data"]=data
            else:
                url=str(b.get("url") or "")
                if not _normalise_post_url(url):continue
                x["url"]=url[:2048]
            ids=_button_custom_emoji_ids(b)
            eid=str(ids[0]) if ids else str(b.get("icon_custom_emoji_id") or "")
            if eid.isdigit():x["icon_custom_emoji_id"]=eid
            if b.get("style") in {"success","primary","danger"}:x["style"]=b["style"]
            clean.append(x)
        if clean:out.append(clean)
    return out

def _prompt(uid, flow, step, mid=None, **extra):
    data = {"flow": flow, "step": step, "panel_mid": mid, **extra}
    _set_session(uid, data)

def _post_return(uid, chat_id, d, fallback=None, return_cb=None):
    # Explicit navigation from the current action wins over an older session
    # callback. A stale return_cb must never skip one or more Builder pages.
    session_return=str(_session(uid).get("return_cb") or "")
    cb=str(return_cb or fallback or session_return or f"p_open:{d['id']}")
    _title_emoji_panel_clear(uid,chat_id)
    _clear_session(uid)
    mid=int((_active_panel_for_chat(chat_id) or (0,0))[1] or 0)

    # Render the requested parent page before refreshing the preview. Preview
    # sends/edits can involve Telegram media calls; they must not delay the
    # navigation panel itself. builder() already refreshes after its own edit.
    refresh_preview_after_panel = True
    result = None
    if cb.startswith("p_buttons:"):
        result = buttons_menu(chat_id,mid,d)
    elif cb.startswith("p_btn_edit:"):
        try:
            _, _, row_ref, button_ref = cb.split(":", 3)
            button_index = _button_index_from_ref(d, row_ref, button_ref)
            if button_index is not None:
                result = button_settings_menu(chat_id, mid, d, button_index)
        except (TypeError, ValueError):
            pass
    elif cb.startswith("p_button_format:"):
        parts = cb.split(":")
        if len(parts) == 2:
            result = button_rows_menu(chat_id, mid, d)
        elif len(parts) == 3:
            try:
                result = button_format_menu(chat_id, mid, d, int(parts[2]))
            except (TypeError, ValueError):
                result = button_rows_menu(chat_id, mid, d)
    elif cb.startswith("p_media:"):
        result = _open_media_prompt(uid,chat_id,mid,d)
    elif cb.startswith("p_dest:"):
        result = destination_menu(chat_id,mid,d)

    if result is None:
        refresh_preview_after_panel = False
        result = builder(chat_id,mid,d)
    if refresh_preview_after_panel:
        _builder_preview_refresh(uid, chat_id, d)
    return result


def _message_content(msg, limit=4096):
    """Return incoming text/caption while preserving Premium Emoji entities/codes."""
    raw_text = msg.get("text")
    use_caption = raw_text is None or (
        not str(raw_text).strip() and msg.get("caption") is not None
    )
    if use_caption:
        raw_text = msg.get("caption")
    text = str(raw_text or "")

    entities = msg.get("caption_entities") if use_caption else msg.get("entities")
    if not isinstance(entities, list):
        entities = []

    clean = []
    for entity in entities:
        if isinstance(entity, dict) and entity.get("type"):
            clean.append(dict(entity))

    # Some Telegram clients/flows can deliver a custom-emoji-only input where
    # the useful content is represented by the custom_emoji entities but the
    # plain text field is empty. Rebuild that input from the imported emoji
    # pack fallback so Title/Name editors don't incorrectly report "empty".
    if not text.strip():
        custom = [
            e for e in clean
            if e.get("type") == "custom_emoji" and str(e.get("custom_emoji_id") or "").isdigit()
        ]
        if custom:
            lookup = {}
            try:
                for pack in _emoji_packs().values():
                    if not isinstance(pack, dict):
                        continue
                    for item in pack.get("emojis") or []:
                        if isinstance(item, dict) and item.get("custom_emoji_id"):
                            lookup[str(item["custom_emoji_id"])] = str(item.get("emoji") or "⭐️")
            except Exception as exc:
                print(f"MESSAGE CUSTOM EMOJI FALLBACK ERROR: {exc}", flush=True)

            custom.sort(key=lambda e: int(e.get("offset", 0) or 0))
            rebuilt = []
            rebuilt_entities = []
            out_offset = 0
            for entity in custom:
                emoji_id = str(entity.get("custom_emoji_id"))
                fallback = lookup.get(emoji_id, "⭐️")
                rebuilt.append(fallback)
                rebuilt_entities.append({
                    "type": "custom_emoji",
                    "offset": _utf16_len("".join(rebuilt[:-1])),
                    "length": _utf16_len(fallback),
                    "custom_emoji_id": emoji_id,
                })
            text = "".join(rebuilt)
            clean = rebuilt_entities

    return text[:int(limit or 4096)], clean


def _prepare_post_name_content(msg, limit=100):
    """Normalize Post Name text while keeping custom-emoji entity offsets exact."""
    text, entities = _message_content(msg, 4096)
    text, entities = _expand_emoji_codes(text, entities)

    # Telegram MessageEntity offsets are UTF-16 based. If the user sends
    # leading whitespace before a Premium Emoji, normal Python strip() would
    # move the emoji in the stored text without moving its entity offset.
    leading_units = _utf16_length(text) - _utf16_length(text.lstrip())
    text = text.strip()[:int(limit or 100)]

    adjusted = []
    for entity in entities or []:
        try:
            offset = int(entity.get("offset", 0)) - leading_units
            length = int(entity.get("length", 0))
        except Exception:
            continue
        if offset >= 0 and length > 0 and offset + length <= _utf16_length(text):
            item = dict(entity)
            item["offset"] = offset
            item["length"] = length
            adjusted.append(item)

    return text, _valid_entities(text, adjusted)

def _post_name_premium_ids(entities):
    """Return the exact Premium Emoji IDs present in a Post Name."""
    out = []
    for entity in entities or []:
        if not isinstance(entity, dict) or entity.get("type") != "custom_emoji":
            continue
        emoji_id = str(entity.get("custom_emoji_id") or "").strip()
        if emoji_id and emoji_id.isdigit() and emoji_id not in out:
            out.append(emoji_id)
    return out


def _entity_payload(entities):
    return [dict(e) for e in (entities or []) if isinstance(e, dict) and e.get("type")]


def _utf16_length(value):
    return len(str(value).encode("utf-16-le")) // 2


def _valid_entities(text, entities):
    limit = _utf16_length(text)
    out = []
    for entity in entities or []:
        try:
            offset = int(entity.get("offset", 0))
            length = int(entity.get("length", 0))
        except Exception:
            continue
        if offset >= 0 and length > 0 and offset + length <= limit:
            out.append(dict(entity))
    return out


def _expand_emoji_codes(text, entities):
    """Disable retired {numeric_id} custom emoji syntax."""
    return str(text or ""), _entity_payload(entities)


def _imported_buttons_from_message(msg):
    markup = msg.get("reply_markup") or {}
    keyboard = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    if not isinstance(keyboard, list) or not keyboard:
        return None, []
    rows, flat = [], []
    for source_row in keyboard:
        if not isinstance(source_row, list):
            continue
        row = []
        for source in source_row:
            if not isinstance(source, dict):
                continue
            label = str(source.get("text") or "").strip()
            if not label:
                continue
            item = {"text": label[:64]}
            if source.get("url"):
                item.update({"kind": "url", "url": str(source["url"])[:2048]})
            elif isinstance(source.get("copy_text"), dict) and source["copy_text"].get("text"):
                item.update({"kind": "copy", "copy_text": str(source["copy_text"]["text"])[:256]})
            else:
                # Foreign callback handlers cannot be transferred to this bot.
                item.update({"kind": "callback", "data": "noop:" + uuid.uuid4().hex[:8]})
            style = source.get("style")
            if style in {"success", "primary", "danger"}:
                item["style"] = style
            icon_id = str(source.get("icon_custom_emoji_id") or "").strip()
            if icon_id.isdigit():
                item["custom_emoji_ids"] = [icon_id]
                item["custom_emoji_id"] = icon_id
            row.append(item)
            flat.append(item)
        if row:
            rows.append(row)
    return (rows, flat) if flat else (None, [])


def _import_post_fields(d, msg, buttons_only=False):
    source_rows, imported = _imported_buttons_from_message(msg)
    # A source post without inline buttons is valid. Button-only import becomes
    # a harmless no-op; full post import still imports its text/media.
    if not source_rows and buttons_only:
        return True, "This source post has no inline buttons to import."
    source_rows = source_rows or []
    imported = imported or []
    if not buttons_only:
        raw = msg.get("text") if msg.get("text") is not None else msg.get("caption")
        entities = msg.get("entities") if msg.get("text") is not None else msg.get("caption_entities")
        media = extract_media(msg)
        if not str(raw or "").strip() and not media:
            return False, "This source post contains no importable text or media."
        d["title"] = str(raw or "")[:4096]
        d["title_entities"] = _valid_entities(d["title"], entities or [])
        d["media_items"] = [media] if media else []
        d["media"] = copy.deepcopy(media) if media else None
        d["button_items"] = imported
        d["button_row_formats"] = [max(1, min(5, len(row))) for row in source_rows]
        d["button_row_explicit"] = [True] * len(d["button_row_formats"])
    else:
        existing = _button_items_get(d)
        old_formats = list(d.get("button_row_formats") or [])
        old_explicit = list(d.get("button_row_explicit") or [False] * len(old_formats))
        if not existing:
            old_formats, old_explicit = [], []
        existing.extend(copy.deepcopy(imported))
        d["button_items"] = existing
        d["button_row_formats"] = old_formats + [max(1, min(5, len(row))) for row in source_rows]
        d["button_row_explicit"] = old_explicit + [True] * len(source_rows)
    _button_state_sync(d)
    return True, f"Imported {len(imported)} button(s) in {len(source_rows)} row(s)."


_ADMIN_TEXT_LOCKS_GUARD = threading.Lock()
_ADMIN_TEXT_LOCKS = {}


def _admin_text_lock(uid):
    key = int(uid)
    with _ADMIN_TEXT_LOCKS_GUARD:
        lock = _ADMIN_TEXT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ADMIN_TEXT_LOCKS[key] = lock
        return lock


def _handle_admin_text_unlocked(uid, chat_id, msg):
    s = _session(uid)
    if not s:
        return False
    text = str(msg.get("text") or msg.get("caption") or "")
    step = s.get("step")

    if s.get("flow") == "post_bulk_button_links" and step == "link":
        pid=str(s.get("pid") or ""); d=draft_load(pid,uid)
        items=_button_items_get(d) if d else []
        try: idx=int(s.get("button_index") or 0)
        except (TypeError,ValueError): idx=0
        value=_extract_post_url(text)
        if not d or idx<0 or idx>=len(items):
            _clear_session(uid)
            if d: _post_return(uid,chat_id,d,fallback=f"p_open:{pid}")
            return True
        if not value:
            send(chat_id,f"Invalid URL for Button {idx+1}. Send http://, https://, or tg:// link; this button is still waiting.")
            return True
        button=items[idx]; button["kind"]="url"; button["url"]=value[:2048]
        button.pop("data",None); button.pop("copy_text",None)
        if not draft_save(d):
            send(chat_id,"Could not save this link. Please send it again.")
            return True
        for message_id in (int(s.get("prompt_mid") or 0),int(msg.get("message_id") or 0)):
            if message_id:
                try: tg("deleteMessage",{"chat_id":int(chat_id),"message_id":message_id})
                except Exception: pass
        next_idx=idx+1
        if next_idx<len(items):
            label=str(items[next_idx].get("text") or "Button")[:80]
            prompt_result=send(chat_id,f"Set new link for Button {next_idx+1}: {label}\nSend a URL (https://, http://, or tg://).")
            prompt_mid=int((prompt_result.get("result") or {}).get("message_id") or 0) if prompt_result.get("ok") else 0
            _set_session(uid,{"flow":"post_bulk_button_links","step":"link","pid":pid,"button_index":next_idx,"prompt_mid":prompt_mid,"panel_mid":s.get("panel_mid")})
            return True
        _clear_session(uid)
        d["updated_at"]=time.time()
        if draft_save(d):
            _builder_preview_refresh(uid,chat_id,d)
            _post_return(uid,chat_id,d,fallback=f"p_open:{pid}")
        else:
            panel_send(uid,chat_id,"Links were processed, but the final save failed. Please reopen the draft and check it.",[[btn("Back",f"p_open:{pid}")]])
        return True

    if s.get("flow") == "post_import_buttons_links" and step == "link":
        pid = str(s.get("pid") or "")
        d = draft_load(pid, uid)
        try:
            idx = int(s.get("button_index") or 0)
        except (TypeError, ValueError):
            idx = 0
        items = _button_items_get(d) if d else []
        value = _extract_post_url(text)
        if not d or idx < 0 or idx >= len(items):
            _clear_session(uid)
            if d:
                _post_return(uid, chat_id, d, fallback="p_buttons:" + pid)
            else:
                panel_send(uid, chat_id, "The target draft is unavailable. Open the Post Builder and try again.", [[btn("Post Builder", "post")]])
            return True
        if not value:
            send(chat_id, "⚠️ Send a valid link starting with https://, http://, or tg://. This button is still waiting for its link.")
            return True
        button = items[idx]
        button["kind"] = "url"
        button["url"] = value[:2048]
        button.pop("data", None)
        button.pop("copy_text", None)
        if not draft_save(d):
            send(chat_id, "❌ Could not save this link. Please send it again.")
            return True
        _builder_preview_refresh(uid, chat_id, d)
        old_prompt = int(s.get("prompt_mid") or 0)
        for message_id in (old_prompt, int(msg.get("message_id") or 0)):
            if message_id:
                try:
                    tg("deleteMessage", {"chat_id": int(chat_id), "message_id": message_id})
                except Exception as exc:
                    print(f"POST BUTTON LINK MESSAGE DELETE ERROR uid={uid} mid={message_id}: {exc}", flush=True)
        next_idx = idx + 1
        end_idx = int(s.get("button_end_index") or len(items))
        start_idx = int(s.get("button_start_index") or 0)
        imported_count = max(1, end_idx - start_idx)
        if next_idx < end_idx:
            next_label = str(items[next_idx].get("text") or "Button")[:80]
            prompt_result = send(chat_id, f"🔗 Link for button {next_idx - start_idx + 1}/{imported_count}: {next_label}\nSend its URL.")
            prompt_mid = int((prompt_result.get("result") or {}).get("message_id") or 0) if prompt_result.get("ok") else 0
            _set_session(uid, {"flow": "post_import_buttons_links", "step": "link", "pid": pid, "button_index": next_idx, "button_end_index": end_idx, "button_start_index": start_idx, "prompt_mid": prompt_mid, "panel_mid": s.get("panel_mid"), "return_cb": "p_buttons:" + pid})
            return True
        _clear_session(uid)
        _post_return(uid, chat_id, d, fallback="p_buttons:" + pid)
        return True

    if s.get("flow") in {"post_import", "post_import_buttons"} and step == "source":
        buttons_only = s.get("flow") == "post_import_buttons"
        pid = str(s.get("pid") or "")
        d = draft_load(pid, uid) if (buttons_only or pid) else new_draft(uid)
        if d and not buttons_only and not pid:
            d["name"] = "Imported Post"
        if not d:
            _clear_session(uid)
            send(chat_id, "The target draft is unavailable. Open the Post Builder and try again.")
            return True
        existing_button_count = len(_button_items_get(d)) if buttons_only else 0
        ok, detail = _import_post_fields(d, msg, buttons_only=buttons_only)
        if not ok:
            send(chat_id, "⚠️ " + detail)
            return True
        if not draft_save(d):
            send(chat_id, "❌ Imported data could not be saved.")
            return True
        # The source is no longer needed once its content/buttons are safely
        # persisted in the draft. Keep it if validation or saving failed.
        source_mid = int(msg.get("message_id") or 0)
        if source_mid:
            try:
                deleted = tg("deleteMessage", {"chat_id": chat_id, "message_id": source_mid})
                if not deleted.get("ok") and "message to delete not found" not in str(deleted.get("description") or "").lower():
                    print(f"POST IMPORT SOURCE CLEANUP ERROR uid={uid} message={source_mid}: {deleted}", flush=True)
            except Exception as cleanup_error:
                print(f"POST IMPORT SOURCE CLEANUP ERROR uid={uid} message={source_mid}: {cleanup_error}", flush=True)
        log_activity(uid, "post_imported", {"draft_id": d["id"], "buttons_only": buttons_only, "button_count": len(_button_items_get(d))})
        if buttons_only:
            items = _button_items_get(d)
            imported_start = max(0, min(len(items), existing_button_count))
            imported_count = len(items) - imported_start
            if imported_count <= 0:
                _clear_session(uid)
                _post_return(uid, chat_id, d, fallback="p_buttons:" + str(d["id"]))
                return True
            # Only newly imported buttons need URL mapping. Existing buttons in
            # this draft keep their current links and callback/copy behavior.
            for item in items[imported_start:]:
                item["kind"] = "callback"
                item.pop("url", None)
                item["data"] = "pending:" + uuid.uuid4().hex[:12]
                item.pop("copy_text", None)
            draft_save(d)
            _builder_preview_refresh(uid, chat_id, d)
            _clear_session(uid)
            first_label = str(items[imported_start].get("text") or "Button")[:80]
            prompt_result = send(chat_id, f"🔗 Link for button 1/{imported_count}: {first_label}\nSend its URL.")
            prompt_mid = int((prompt_result.get("result") or {}).get("message_id") or 0) if prompt_result.get("ok") else 0
            _set_session(uid, {"flow": "post_import_buttons_links", "step": "link", "pid": str(d["id"]), "button_index": imported_start, "button_end_index": len(items), "button_start_index": imported_start, "prompt_mid": prompt_mid, "panel_mid": s.get("panel_mid"), "return_cb": "p_buttons:" + str(d["id"])})
            return True
        _clear_session(uid)
        send(chat_id, "✅ " + detail + " Caption and media were imported.")
        # Imported post buttons must get fresh URLs; do not silently reuse source links.
        items = _button_items_get(d)
        if items:
            for item in items:
                item["kind"] = "callback"
                item.pop("url", None)
                item["data"] = "pending:" + uuid.uuid4().hex[:12]
                item.pop("copy_text", None)
            if not draft_save(d):
                send(chat_id, "⚠️ Post imported, but button links could not be prepared. Please open Links in the Builder.")
                _post_return(uid, chat_id, d, fallback="p_open:" + str(d["id"]))
                return True
            _builder_preview_refresh(uid, chat_id, d)
            first_label = str(items[0].get("text") or "Button")[:80]
            prompt_result = send(chat_id, f"🔗 Link for button 1/{len(items)}: {first_label}\\nSend its URL.")
            prompt_mid = int((prompt_result.get("result") or {}).get("message_id") or 0) if prompt_result.get("ok") else 0
            _set_session(uid, {"flow": "post_import_buttons_links", "step": "link", "pid": str(d["id"]), "button_index": 0, "button_end_index": len(items), "button_start_index": 0, "prompt_mid": prompt_mid, "return_cb": "p_open:" + str(d["id"])})
            return True
        _post_return(uid, chat_id, d, fallback="p_open:" + str(d["id"]))
        return True

    if s.get("flow") == "font" and step == "text":
        style_id = s.get("style", "1")
        input_entities = msg.get("entities") if msg.get("text") is not None else msg.get("caption_entities")
        converted, custom_entities = font_convert_with_custom_emojis(text, style_id, input_entities or [])

        # Telegram sendMessage has a 4096-character text limit. Reject an
        # over-limit conversion instead of silently truncating the user's text
        # or letting Telegram reject the final message. The session remains
        # active so the user can immediately resend a shorter input.
        if _utf16_len(converted) > 4096:
            send(
                chat_id,
                "⚠️ Converted text is too long for Telegram. Please send a shorter text.",
            )
            return True

        log_activity(uid, "font_convert", {
            "style": str(style_id),
            "input_length": len(text),
            "output_length": len(converted),
            "custom_emoji_count": len(custom_entities),
        })
        _clear_session(uid)
        send_payload = {"chat_id": chat_id, "text": converted}
        if custom_entities:
            send_payload["entities"] = custom_entities
        _content_tg("sendMessage", send_payload)
        panel_send(uid, chat_id, _page_text("font_result"), [
            [btn("🔁 Same Font", f"font_style:{style_id}")],
            [btn("Back", "font")],
        ])
        return True

    if s.get("flow") == "users" and step == "add":
        if not is_admin(uid):
            _clear_session(uid); return True
        if not re.fullmatch(r"\d{1,20}",text.strip()):
            send(chat_id,"⚠️ Send the numeric Telegram User ID."); return True
        _prompt(uid,"users","add_duration",mid=s.get("panel_mid"),target_uid=int(text.strip()))
        edit(chat_id,int(s.get("panel_mid") or 0),"⏱ ADD USER\n\nSend a duration such as 7D, or 0D for unlimited access.",[[btn("Back","users_add")]])
        return True

    if s.get("flow") == "users" and step == "add_duration":
        if not is_admin(uid):
            _clear_session(uid); return True
        ok,result=add_user_access(uid,int(s.get("target_uid") or 0),text.strip())
        _clear_session(uid)
        if ok:
            info=result
            username="@"+str(info["username"]) if info.get("username") else "—"
            send(chat_id,'✨ USER ADDED\n\nUsᴇʀɴᴀᴍᴇ  <code>'+_html_escape(username)+'</code>\nUsᴇʀ ID   <code>'+_html_escape(info["telegram_id"])+'</code>\nExᴘɪʀʏ    <code>'+_html_escape(_format_user_datetime(info.get("expires_at"))) + '</code>')
        else:
            panel_send(uid,chat_id,"❌ "+str(result),[[btn("🔁 Try Again","users_add")],[btn("Back","users")]])
        return True

    if s.get("flow") == "users" and step in {"unblock","extend"}:
        if not is_admin(uid):
            _clear_session(uid); return True
        target=int(s.get("target_uid") or 0)
        ok,result=update_user_access(uid,target,text.strip(),step)
        _clear_session(uid)
        if ok:user_details_menu(chat_id,int(s.get("panel_mid") or 0),target)
        else:panel_send(uid,chat_id,"❌ "+str(result),[[btn("Back",str(s.get("back") or "users"))]])
        return True


    if s.get("flow") == "post_new" and step == "name":
        name_text,name_entities=_prepare_post_name_content(msg,100)
        value = name_text
        if not value:
            send(chat_id, "⚠️ Post Name cannot be empty.")
            return True
        pid = str(s.get("pid") or "")
        d = draft_load(pid, uid) if pid else None
        if d is None:
            d = new_draft(uid)
        d["name"] = value
        d["name_entities"] = _valid_entities(value,name_entities)
        d["name_premium_emoji_ids"] = _post_name_premium_ids(d["name_entities"])
        if not draft_save(d):
            _clear_session(uid)
            send(chat_id, "❌ Could not create the Post because MongoDB draft storage failed. Please try again.")
            return True
        log_activity(uid, "draft_created", {"draft_id": d["id"], "name": value})
        _clear_session(uid)

        # Keep the existing panel ID; navigation must edit the same panel.
        # Preview refresh is separate and must not delete/recreate the panel.
        old_mid = int(s.get("panel_mid") or (_active_panel_for_chat(chat_id) or (0,0))[1] or 0)
        _delete_admin_input_async(chat_id, msg.get("message_id"))
        builder(chat_id, old_mid or None, d)
        return True

    if s.get("flow") == "admin":
        if not is_admin(uid):
            _clear_session(uid)
            return True
        if step == "nonuser":
            input_entities=msg.get("entities") if msg.get("text") is not None else msg.get("caption_entities")
            ok, err = _save_nonuser_message(uid, text, input_entities or [])
            _clear_session(uid)
            panel_send(uid, chat_id, _page_text("admin_root"), [[btn("🔤 FONT","font")],[btn("📝 POST","post")],[btn("👥 USERS","users")],[btn("🚫 NON-USER MESSAGE","nonuser_message")]])
            if not ok:
                send(chat_id, f"❌ {err}")
            return True

        if step == "emoji_pack_add":
            _clear_session(uid)
            send(chat_id, "Emoji-pack importing has been removed. Existing imported packs are no longer loaded or used.")
            return True


    pid = str(s.get("pid") or "")
    d = draft_load(pid, uid) if pid else None
    if not d:
        _clear_session(uid)
        post_menu(chat_id)
        return True

    if step in {"media","media_replace"}:
        choice = s.get("media_choice")
        if (choice=="normal" and msg.get("text")) or (choice=="embed" and not msg.get("text")):
            panel_send(uid, chat_id, "Upload a file." if choice=="normal" else "Send a direct media URL.",
                       [[btn("Back",f"p_media:{pid}")]])
            return True
    if step == "name":
        name_text,name_entities=_prepare_post_name_content(msg,100)
        value = name_text
        if not value:
            panel_send(uid,chat_id,"Nᴀᴍᴇ cannot be empty.",[[btn("Back",f"p_open:{pid}",style="primary")]])
            return True
        d["name"] = value
        d["name_entities"] = _valid_entities(value,name_entities)
        d["name_premium_emoji_ids"] = _post_name_premium_ids(d["name_entities"])
    elif step == "rich_title":
        rich_text=str(msg.get("text") or "").strip()
        rich_format=str(s.get("rich_format") or "")
        if not rich_text or rich_format not in {"html","markdown"}:
            panel_send(uid,chat_id,"Rich Post content is empty or the format is invalid.",[[btn("Back",f"p_rich_post:{pid}")]])
            return True
        d["rich_title_format"]=rich_format
        d["rich_title_content"]=rich_text[:20000]
        d["rich_title_title_html"]=""
        d["title"]=""
        d["title_entities"]=[]
        d["updated_at"]=time.time()
    elif step == "title":
        d["rich_title_format"]=""
        d["rich_title_content"]=""
        d["rich_title_title_html"]=""
        # Accept normal text, Premium/custom-emoji entities, and {CUSTOM_EMOJI_ID}
        # codes in the same Title input. A custom-emoji-only title is valid too.
        title_text, title_entities = _message_content(msg, 4096)
        title_text, title_entities = _expand_emoji_codes(title_text, title_entities)
        # Normal Title accepts plain text; strip pasted HTML markup and decode
        # entities only when no Telegram formatting entities need their offsets.
        if not title_entities:
            title_text = html_lib.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", title_text))
            title_text = re.sub(r"[ \t]{2,}", " ", title_text).strip()
        if not title_text.strip():
            panel_send(uid,chat_id,"Tɪᴛʟᴇ cannot be empty.",[[btn("Back",f"p_open:{pid}",style="primary")]])
            return True
        d["title"] = title_text
        d["title_entities"] = _valid_entities(title_text, title_entities)
        # Accept media attached directly to the Title input as a captioned post.
        title_media = extract_media(msg)
        if title_media:
            d["media_items"] = [title_media]
            d["media"] = copy.deepcopy(title_media)
        # The counter is active only while a count token exists in the title.
        # Removing the token resets its saved progress; adding {Ncount} starts at N.
        token_start = _post_count_token(title_text)
        if token_start is None:
            d["title_count"] = 0
        else:
            # Store the count immediately before the first displayed value.
            d["title_count"] = max(0, int(token_start or 0) - _post_count_step(title_text))
    elif step in {"media", "media_replace"} and msg.get("text") and text.strip().lower() != "none":
        url = msg["text"].strip()
        if not _embed_block(url) or (d.get("edit_target") or {}).get("has_media"):
            panel_send(uid,chat_id,"Send a direct HTTP(S) media URL or upload a file. Existing media posts require a file.",[[btn("Back",f"p_open:{pid}")]])
            return True
        if not d.get("embed_url"):
            d.update(embed_style="inside", embed_position="bottom", embed_size="large")
        d.update(embed_url=url, media_items=[], media=None)
        d.pop("cover_file_id", None)
        d.pop("edit_cover_file_id", None)
    elif step == "media":
        d["embed_url"] = ""
        if d.get("rich_title_content") and text.strip().lower() != "none":
            panel_send(uid,chat_id,"Rich Post text-only mode is active. Replace it with a normal Title before adding separate media.",[[btn("Back",f"p_rich_post:{pid}",style="primary")]])
            return True
        if text.strip().lower() == "none":
            d["media_items"] = []
            d["media"] = None
        else:
            media = extract_media(msg)
            if not media:
                panel_send(uid,chat_id,"Sᴇɴᴅ a photo, video, GIF/animation, audio, voice or document. Highest available photo size is selected automatically. For original, uncompressed quality, send media as a File/Document.",[[btn("Back",f"p_media:{pid}",style="primary")]])
                return True
            d["media_items"] = [media]
            d["media"] = copy.deepcopy(media)
    elif step == "edit_cover":
        if not _edit_video_item(d):
            panel_send(uid,chat_id,"Select a single video first.",[[btn("Back",f"p_open:{pid}")]])
            return True
        cover_file_id=""
        cover_media=extract_media(msg)
        if cover_media and cover_media.get("type")=="photo":
            cover_file_id=str(cover_media.get("file_id") or "")
        else:
            document=msg.get("document") or {}
            mime_type=str(document.get("mime_type") or "").lower()
            if mime_type.startswith("image/") and document.get("file_id"):
                cover_file_id=str(document.get("file_id"))
        if not cover_file_id:
            panel_send(uid,chat_id,"Sᴇɴᴅ a cover image as a photo or an image file/document.",[[btn("Back",f"p_open:{pid}",style="primary")]])
            return True
        d["edit_cover_file_id"]=cover_file_id
        d["edit_cover_document"]=not bool(msg.get("photo"))
        d["edit_cover_target"]=_edit_video_item(d)["file_id"]
    elif step == "media_replace":
        d["embed_url"] = ""
        media = extract_media(msg)
        if not media:
            panel_send(uid,chat_id,"Sᴇɴᴅ the replacement media.",[[btn("Back",f"p_media:{pid}",style="primary")]])
            return True
        items = _media_items_get(d)
        try: idx = int(s.get("media_index"))
        except (TypeError,ValueError): idx = -1
        if idx < 0 or idx >= len(items):
            panel_send(uid,chat_id,"Mᴇᴅɪᴀ item no longer exists.",[[btn("Back",f"p_media:{pid}",style="primary")]])
            return True
        items[idx] = media
        d["media_items"] = items
        d["media"] = copy.deepcopy(items[0]) if items else None
    elif step in {"button_add", "button_edit"}:
        input_entities=msg.get("entities") if msg.get("text") is not None else msg.get("caption_entities")
        if step=="button_edit" and "|" in text:text=text.split("|",1)[0]
        parsed=parse_button_text(text,input_entities or [])
        if not parsed:
            panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ Tᴇxᴛ cannot be empty.",[[btn("Back",f"p_buttons:{pid}",style="primary")]]);return True
        if step=="button_edit":
            i=_button_index_from_ref(d,str(s.get("row","")),str(s.get("button","")));old=_button_get(d,i) if i is not None else None
            if old is None:return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
            parsed["kind"]=old.get("kind") or "callback";parsed["data"]=old.get("data") or ("noop:"+uuid.uuid4().hex[:8])
            if old.get("response_text") is not None:parsed["response_text"]=str(old.get("response_text") or "")[:4096]
            if old.get("replace_callback_query_message") is not None:parsed["replace_callback_query_message"]=bool(old.get("replace_callback_query_message"))
            if old.get("response_format") is not None:parsed["response_format"]=str(old.get("response_format") or "plain")
            if old.get("kind")=="copy":parsed["kind"]="copy";parsed["copy_text"]=str(old.get("copy_text") or "")[:256];parsed.pop("data",None)
            elif old.get("url"):parsed["kind"]="url";parsed["url"]=old["url"]
            if old.get("style") is not None:parsed["style"]=old["style"]
            elif d.get("button_default_style") in {"primary","success","danger"}:parsed["style"]=d["button_default_style"]
            if not _button_replace(d,i,parsed):return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        else:
            parsed["kind"]="callback";parsed["data"]="noop:"+uuid.uuid4().hex[:8]
            default_style=str(d.get("button_default_style") or "")
            if default_style in {"primary","success","danger"}:parsed["style"]=default_style
            _button_append(d,parsed)
    elif step == "button_link":
        raw_value=text.strip()
        value=_extract_post_url(raw_value)
        i=_button_index_from_ref(d,str(s.get("row","")),str(s.get("button","")))
        b=_button_get(d,i) if i is not None else None
        if b is None:
            return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        if raw_value.lower()=="none":
            b.pop("url",None)
            b["kind"]="callback"
            b["data"]=b.get("data") or ("noop:"+uuid.uuid4().hex[:8])
            b.pop("copy_text",None)
        elif _normalise_post_url(value):
            b["kind"]="url"
            b["url"]=_normalise_post_url(value)
            b.pop("copy_text",None)
            b.pop("data",None)
        else:
            ri=s.get("row",""); bi=s.get("button","")
            return panel_send(uid,chat_id,"Sᴇɴᴅ a valid link (https://, http://, tg://, t.me/, www. or a bare domain), or send Nᴏɴᴇ to remove the link.",[[btn("Back",f"p_btn_edit:{pid}:{ri}:{bi}",style="primary")]])
    elif step == "button_copy":
        value=text.strip()
        i=_button_index_from_ref(d,str(s.get("row","")),str(s.get("button","")))
        b=_button_get(d,i) if i is not None else None
        if b is None:
            return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        if not value or len(value)>256:
            ri=s.get("row",""); bi=s.get("button","")
            return panel_send(uid,chat_id,"Cᴏᴘʏ Tᴇxᴛ must be 1-256 characters.",[[btn("Back",f"p_btn_edit:{pid}:{ri}:{bi}",style="primary")]])
        b["kind"]="copy"
        b["copy_text"]=value[:256]
        b.pop("url",None)
        b.pop("data",None)
    elif step == "button_response":
        i=_button_index_from_ref(d,str(s.get("row","")),str(s.get("button","")))
        b=_button_get(d,i) if i is not None else None
        if b is None:
            return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        value=text.strip()
        if value.lower()=="none":
            b.pop("response_text",None)
        elif not value or len(value)>4096:
            ri=s.get("row","");bi=s.get("button","")
            return panel_send(uid,chat_id,"Response must contain 1–4096 characters, or send None to clear it.",[[btn("Back",f"p_btn_edit:{pid}:{ri}:{bi}",style="primary")]])
        else:
            b["response_text"]=value
    elif step == "destination":
        value = text.strip()
        dtype = s.get("target_type")
        if dtype == "user":
            if not re.fullmatch(r"\d{1,20}", value):
                panel_send(uid,chat_id,"Sᴇɴᴅ a valid numeric Telegram User ID.",[[btn("Back",f"p_dest:{d['id']}",style="primary")]])
                return True
            d["target"] = value
            d["target_link"] = ""
        else:
            # Channel delivery accepts ONLY numeric channel IDs.
            # Both 100... and -100... are accepted and normalized to -100....
            channel_id=value
            if not re.fullmatch(r"-?\d{5,20}",channel_id):
                panel_send(uid,chat_id,"Sᴇɴᴅ a valid numeric Cʜᴀɴɴᴇʟ ID.\nExᴀᴍᴘʟᴇ: <code>1001875503950</code> or <code>-1001875503950</code>",[[btn("Back",f"p_dest:{pid}",style="primary")]])
                return True
            if channel_id.startswith("100"):
                channel_id="-"+channel_id
            if not channel_id.startswith("-100"):
                panel_send(uid,chat_id,"Sᴇɴᴅ a valid Cʜᴀɴɴᴇʟ ID starting with 100 or -100.",[[btn("Back",f"p_dest:{pid}",style="primary")]])
                return True
            d["target_link"]=""
            d["target"]=channel_id
        d["target_type"] = dtype
    else:
        return False

    if step in {"title", "button_add", "button_edit"}:
        _title_emoji_panel_clear(uid, chat_id)
    if step in {"name", "title", "media", "media_replace", "edit_cover", "button_add", "button_edit", "button_link", "button_copy", "button_response", "destination"}:
        d["updated_at"]=time.time()
        if not draft_save(d):
            panel_send(uid,chat_id,"Dʀᴀғᴛ could not be saved.",[[btn("Back",f"p_open:{pid}",style="primary")]])
            return True
        log_activity(uid,"draft_updated",{"draft_id":pid,"step":str(step)})
        _delete_admin_input_async(chat_id, msg.get("message_id"))
        _post_return(uid,chat_id,d,fallback=f"p_open:{pid}",return_cb=s.get("return_cb"))
        return True
    d["updated_at"] = time.time()
    if not draft_save(d):
        panel_send(uid,chat_id,"Dʀᴀғᴛ could not be saved.",[[btn("Back",f"p_open:{pid}",style="primary")]])
        return True
    log_activity(uid, "draft_updated", {"draft_id": pid, "step": str(step)})
    _delete_admin_input_async(chat_id, msg.get("message_id"))
    _post_return(uid,chat_id,d,fallback=f"p_open:{pid}",return_cb=s.get("return_cb"))
    return True


def handle_admin_text(uid, chat_id, msg):
    # Telegram may deliver rapid consecutive URL messages concurrently.
    # Serialize each admin's workflow so every URL advances exactly one button
    # in the original message order instead of overwriting the same index.
    with _admin_text_lock(uid):
        return _handle_admin_text_unlocked(uid, chat_id, msg)


def _post_title_menu(pid, draft):
    """Build the unified Title menu without hiding Virtual Editor on media drafts."""
    pid = str(pid or "")
    rows = [[btn("Normal Title", f"p_title:{pid}", emoji_key="5334882760735598374")]]
    has_separate_media = bool(_media_items_get(draft)) or bool((draft.get("edit_target") or {}).get("has_media"))
    editor_base = str(WEBHOOK_URL or "").strip().rstrip("/")
    if has_separate_media:
        # Keep the option visible. The callback explains the required media
        # transition instead of opening a WebApp that would fail with HTTP 409.
        rows.append([btn("Virtual Editor", f"p_rich_post:{pid}", emoji_key="6107391568757397054")])
        note = "Remove the attached media before opening the Virtual Editor."
    elif editor_base.startswith("https://"):
        rows.append([btn("Virtual Editor", web_app=editor_base + "/post-editor?draft_id=" + pid, emoji_key="6107391568757397054")])
        note = "Normal Title is the original Telegram title editor. Virtual Editor supports rich formatting and content blocks."
    else:
        rows.append([btn("Virtual Editor", f"p_rich_post:{pid}", emoji_key="6107391568757397054")])
        note = "The Virtual Editor secure HTTPS URL is not configured."
    rows.append([btn("Back", f"p_open:{pid}", style="primary")])
    return "TITLE\n━━━━━━━━━━━━━━━━━━\n\n" + note, rows


def _media_items_get(d):
    items = d.get("media_items")
    if isinstance(items, list):
        return [copy.deepcopy(x) for x in items if isinstance(x, dict) and x.get("type") and x.get("file_id")]
    media = d.get("media")
    if isinstance(media, dict) and media.get("type") and media.get("file_id"):
        items = [copy.deepcopy(media)]
        d["media_items"] = items
        return items
    d["media_items"] = []
    return []


def _media_sync_legacy(d):
    items = _media_items_get(d)
    d["media_items"] = items
    d["media"] = copy.deepcopy(items[0]) if items else None
    return items


def _media_layout(d):
    value = str(d.get("media_layout") or "auto").lower()
    return value if value in {"auto", "album", "separate"} else "auto"


def _media_type_label(items):
    if not items:
        return "None"
    types = [str(x.get("type") or "media").title() for x in items]
    return f"{len(items)} Media" if len(set(types)) == 1 else f"{len(items)} Media"


def _media_payload_items(d):
    return _media_items_get(d)


def extract_media(msg):
    photos = msg.get("photo") or []
    if photos:
        # Telegram provides multiple photo sizes; retain the highest-resolution
        # file_id rather than relying on the array order.
        best = max(
            (item for item in photos if isinstance(item, dict) and item.get("file_id")),
            key=lambda item: int(item.get("width") or 0) * int(item.get("height") or 0),
            default=None,
        )
        if best:
            return {"type":"photo", "file_id":str(best["file_id"])}
    for typ in ("video", "animation", "audio", "voice", "document"):
        if msg.get(typ):
            media_obj = msg.get(typ) or {}
            result = {"type":typ, "file_id":str(media_obj.get("file_id") or "")}
            if typ == "document":
                result["mime_type"] = str(media_obj.get("mime_type") or "").lower()
            return result
    return None


def _strip_custom_emoji_entities(text, entities):
    source = str(text or "")
    spans = []
    first_id = ""
    for entity in entities or []:
        if not isinstance(entity, dict) or entity.get("type") != "custom_emoji":
            continue
        try:
            off = int(entity.get("offset", 0))
            length = int(entity.get("length", 0))
        except Exception:
            continue
        if off < 0 or length <= 0 or off + length > _utf16_len(source):
            continue
        if not first_id and entity.get("custom_emoji_id"):
            first_id = str(entity.get("custom_emoji_id"))
        start = _utf16_to_py_index(source, off)
        end = _utf16_to_py_index(source, off + length)
        spans.append((start, end))
    for start, end in reversed(spans):
        source = source[:start] + source[end:]
    return source, first_id


def parse_button_text(text, entities=None):
    """Parse Button Text with exactly one Premium Emoji at the start."""
    raw = str(text or "")
    if not raw:
        return None
    incoming = [dict(e) for e in (entities or []) if isinstance(e, dict) and e.get("type")]
    valid_ids = {str(item_id) for item_id, _ in _available_button_emojis()}
    emoji_id = ""
    code_match = re.match(r"^\s*\{(\d{5,30})\}", raw)
    if code_match:
        candidate=str(code_match.group(1))
        if candidate not in valid_ids:
            return None
        emoji_id=candidate
        raw=raw[code_match.end():]
    else:
        leading=len(raw)-len(raw.lstrip())
        for entity in sorted(incoming,key=lambda e:int(e.get("offset",0) or 0)):
            if entity.get("type")!="custom_emoji" or not entity.get("custom_emoji_id"):
                continue
            try:
                off=int(entity.get("offset",0)); length=int(entity.get("length",0))
                start=_utf16_to_py_index(raw,off); end=_utf16_to_py_index(raw,off+length)
            except Exception:
                continue
            candidate=str(entity.get("custom_emoji_id") or "").strip()
            if candidate.isdigit() and candidate in valid_ids and start==leading and end>start:
                emoji_id=candidate
                raw=raw[:start]+raw[end:]
                break
    raw=re.sub(r"\{\d{5,30}\}","",raw)
    if not any(e.get("type") == "custom_emoji" for e in incoming):
        raw = html_lib.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", raw))
    plain=re.sub(r"\s{2,}"," ",raw).strip()[:64]
    if not plain and not emoji_id:
        return None
    out={"text":plain,"key":"b2_"+uuid.uuid4().hex[:10]}
    if emoji_id:
        out["custom_emoji_ids"]=[emoji_id]
        out["custom_emoji_id"]=emoji_id
    return out


def parse_button(text, entities=None):
    raw = str(text or "").strip()
    if "|" not in raw:
        return None
    label, dest = raw.split("|", 1)
    label = label.strip()
    dest = dest.strip()
    if not label or not dest:
        return None

    # Premium emoji codes may appear anywhere inside Button Text.
    code_matches = list(re.finditer(r"\{(\d{5,30})\}", label))
    emoji_id = str(code_matches[0].group(1)) if code_matches else ""
    if code_matches:
        label = re.sub(r"\{\d{5,30}\}", "", label)
    else:
        label, entity_emoji_id = _strip_custom_emoji_entities(label, entities or [])
        emoji_id = entity_emoji_id or ""
    label = re.sub(r"\s{2,}", " ", label).strip()[:64]
    if not label:
        return None

    if code_matches:
        valid_ids = {item_id for item_id, _ in _available_button_emojis()}
        if emoji_id and emoji_id not in valid_ids:
            return None

    out = {"text":label, "key":"b2_" + uuid.uuid4().hex[:10]}
    if emoji_id:
        # Telegram supports one custom emoji icon on an inline button.
        out["custom_emoji_id"] = emoji_id
    if _normalise_post_url(dest):
        out.update({"kind":"url", "url":_normalise_post_url(dest)})
    elif dest.startswith("callback:"):
        data = dest[9:].strip()
        if not data or len(data.encode("utf-8")) > 64:
            return None
        out.update({"kind":"callback", "data":data})
    else:
        return None
    return out


def publish(uid,chat_id,d):
    # Publishing needs resolved chat IDs, not display names. Avoid a blocking
    # getChat lookup for legacy destinations on the Publish action.
    targets=_destination_targets(d)
    if not targets:return destination_menu(chat_id,None,d)
    for item in targets:
        if not publish_payload(d,item["resolved"],preview=True):return panel_send(uid,chat_id,"Nothing to deliver. Add a Post Title or Media first.",[[btn("Back",f"p_open:{d['id']}")]])
    state=_session(uid)
    state["confirm_pending"]={"kind":"publish","pid":d["id"],"targets":targets,"delivery_action":"new"}
    _set_session(uid,state)
    return _execute_publish_confirmation(uid,chat_id,d)

def _execute_post_action_confirmation(uid,chat_id,d):
    pending=_session(uid).get("confirm_pending") or {}
    if pending.get("kind")!="post_action" or str(pending.get("pid"))!=str(d.get("id")):
        return panel_send(uid,chat_id,"Cᴏɴғɪʀᴍᴀᴛɪᴏɴ expired.",[[btn("Back",f"p_open:{d['id']}",style="primary")]])
    action=str(pending.get("action") or "")
    try:
        if action=="media_remove":
            d["embed_url"] = ""
            d["media_items"] = []
            d["media"] = None
        elif action=="media_remove_one":
            items=_media_items_get(d)
            try: idx=int(pending.get("media_index"))
            except (TypeError,ValueError): idx=-1
            if idx < 0 or idx >= len(items):
                return panel_send(uid,chat_id,"Mᴇᴅɪᴀ item no longer exists.",[[btn("Back",f"p_media:{d['id']}",style="primary")]])
            items.pop(idx)
            d["media_items"]=items
            d["media"]=copy.deepcopy(items[0]) if items else None
        elif action=="color_set":
            i=_button_index_from_ref(d,str(pending.get("row","")),str(pending.get("button","")));bb=_button_get(d,i) if i is not None else None
            if bb is None:return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{d['id']}",style="primary")]])
            style=str(pending.get("style") or "none");bb.pop("style",None) if style=="none" else bb.__setitem__("style",style);_button_state_sync(d)
        elif action=="row_format_set":
            if not _button_apply_row_format(d,pending.get("row_index"),pending.get("button_format")):return panel_send(uid,chat_id,"Iɴᴠᴀʟɪᴅ button row format.",[[btn("Back",f"p_button_format:{d['id']}",style="primary")]])
        elif action=="emoji_set":
            i=_button_index_from_ref(d,str(pending.get("row","")),str(pending.get("button","")));bb=_button_get(d,i) if i is not None else None
            if bb is None:return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{d['id']}",style="primary")]])
            eid=str(pending["emoji_id"]).strip()
            bb["custom_emoji_ids"]=[eid]
            bb["custom_emoji_id"]=eid
            bb.pop("rich_text",None)
            bb.pop("premium_emoji_fallbacks",None)
            _button_state_sync(d)
        elif action=="emoji_clear":
            i=_button_index_from_ref(d,str(pending.get("row","")),str(pending.get("button","")));bb=_button_get(d,i) if i is not None else None
            if bb is None:return panel_send(uid,chat_id,"Bᴜᴛᴛᴏɴ no longer exists.",[[btn("Back",f"p_buttons:{d['id']}",style="primary")]])
            bb.pop("custom_emoji_id",None)
            bb.pop("custom_emoji_ids",None)
            bb.pop("premium_emoji_fallbacks",None)
            rich_text=bb.get("rich_text")
            if isinstance(rich_text,list):
                plain="".join(str(part) for part in rich_text if isinstance(part,str)).strip()
                bb["text"]=plain
                bb.pop("rich_text",None)
            _button_state_sync(d)
        else:return panel_send(uid,chat_id,"Uɴᴋɴᴏᴡɴ action.",[[btn("Back",f"p_open:{d['id']}",style="primary")]])
        d["updated_at"]=time.time()
        if not draft_save(d):
            return panel_send(uid,chat_id,"Fᴀɪʟᴇᴅ to save the change.",[[btn("Back",f"p_open:{d['id']}",style="primary")]])
        log_activity(uid,"draft_action_confirmed",{"draft_id":d["id"],"action":action})
        return_cb=str(pending.get("return_cb") or f"p_open:{d['id']}")
        state=_session(uid); state["return_cb"]=return_cb; _set_session(uid,state)
        _post_return(uid,chat_id,d)
        return True
    except Exception as exc:
        print(f"POST ACTION CONFIRM ERROR uid={uid} action={action}: {exc}",flush=True)
        return panel_send(uid,chat_id,"Fᴀɪʟᴇᴅ to complete the action.",[[btn("Back",f"p_open:{d['id']}",style="primary")]])



def _apply_post_action_without_confirmation(uid,chat_id,d,pending):
    """Apply an already-selected Builder edit immediately, without a confirm screen."""
    state=_session(uid)
    state["confirm_pending"]=copy.deepcopy(pending or {})
    _set_session(uid,state)
    return _execute_post_action_confirmation(uid,chat_id,d)



def _delivery_window_seconds(uid):
    return 86400 if is_admin(uid) else 21600

def _delivery_expire_if_needed(uid,d):
    info=d.get("last_delivery")
    if not isinstance(info,dict): return None
    try: until=float(info.get("edit_until") or 0)
    except Exception: until=0
    if until<=time.time():
        d.pop("last_delivery",None); d["updated_at"]=time.time(); draft_save(d)
        return None
    return info

def _delivery_record(uid,target,message,method):
    mid=int((message or {}).get("message_id") or 0)
    if not mid:return None
    now=time.time()
    return {"target":str(target),"message_id":mid,"method":str(method),"sent_at":now,"edit_until":now+_delivery_window_seconds(uid)}

def _edit_delivery_message(info,payload):
    if str(info.get("method") or "")=="sendRichMessage":
        chat_id=str(info.get("target") or "");message_id=int(info.get("message_id") or 0)
        if not chat_id or not message_id:return {"ok":False,"description":"Rich delivery message is missing."}
        method,data=payload
        if method!="sendRichMessage" or not isinstance(data,dict) or not data.get("rich_message"):
            return {"ok":False,"description":"Rich delivery payload is missing."}
        edit_payload={"chat_id":chat_id,"message_id":message_id,"rich_message":copy.deepcopy(data["rich_message"]),
                      "reply_markup":copy.deepcopy(data.get("reply_markup") or {"inline_keyboard":[]})}
        return tg("editMessageText",edit_payload)
    # A copied delivery has its own destination ID. Never edit its source or delete it.
    chat_id=str(info.get("target") or "");message_id=int(info.get("message_id") or 0);method,data=payload;data=copy.deepcopy(data)
    if method=="sendMessage":
        req={"chat_id":chat_id,"message_id":message_id,"text":str(data.get("text") or "")}
        if data.get("link_preview_options"):
            req["link_preview_options"] = data["link_preview_options"]
        if data.get("entities"):req["entities"]=data["entities"]
        if data.get("reply_markup"):req["reply_markup"]=data["reply_markup"]
        return tg("editMessageText",req)
    if method=="sendVoice":
        req={"chat_id":chat_id,"message_id":message_id,"caption":str(data.get("caption") or "")}
        if data.get("caption_entities"):req["caption_entities"]=data["caption_entities"]
        if data.get("reply_markup"):req["reply_markup"]=data["reply_markup"]
        return tg("editMessageCaption",req)
    field={"sendPhoto":"photo","sendVideo":"video","sendAnimation":"animation","sendAudio":"audio","sendVoice":"voice","sendDocument":"document"}.get(method)
    if field:
        media={"type":field,"media":str(data.get(field) or "")}
        if data.get("caption") is not None:media["caption"]=data["caption"]
        if data.get("caption_entities"):media["caption_entities"]=data["caption_entities"]
        req={"chat_id":chat_id,"message_id":message_id,"media":media}
        if data.get("reply_markup"):req["reply_markup"]=data["reply_markup"]
        return tg("editMessageMedia",req)
    return {"ok":False,"description":"This media type cannot be edited directly."}

def _media_group_payloads(d, target, title="", entities=None):
    items=_media_items_get(d)
    layout=_media_layout(d)
    if len(items)<2 or layout=="separate":
        return []
    if not all(str(x.get("type") or "") in {"photo","video"} and x.get("file_id") for x in items):
        return []
    entities=entities or []
    groups=[]
    for start in range(0,len(items),10):
        group=items[start:start+10]
        album=[]
        for idx,item in enumerate(group):
            entry={"type":str(item["type"]),"media":str(item["file_id"])}
            if start==0 and idx==0 and title:
                entry["caption"]=title[:1024]
                valid=_valid_entities(title[:1024],entities)
                if valid: entry["caption_entities"]=valid
            album.append(entry)
        groups.append(("sendMediaGroup",{"chat_id":target,"media":album}))
    return groups


def _publish_new(uid,d,target,preview_chat_id=None,count_value=None,update_count=True,refresh_preview=True,persist=True):
    title_template=str(d.get("title") or "").strip()
    count_template=_post_count_template(d)
    token_start=_post_count_token(count_template)
    current_count=max(0,int(d.get("title_count") or 0))
    next_count=(
        int(count_value) if count_value is not None else _post_count_next_value(count_template,current_count)
    ) if token_start is not None else None
    title,entities=(
        _replace_post_count(title_template,_entity_payload(d.get("title_entities") or []),next_count)
        if next_count is not None else (title_template,_entity_payload(d.get("title_entities") or []))
    )
    group_payloads=_media_group_payloads(d,target,title,entities)
    _button_state_sync(d)
    has_buttons=bool(_button_items_get(d))
    if group_payloads and not has_buttons and not _rich_requested(d):
        last=None
        for method,data in group_payloads:
            result=_content_tg(method,data)
            if not result.get("ok"):
                return result
            last=result
        if last and last.get("ok"):
            if update_count and next_count is not None: d["title_count"]=next_count
            d["updated_at"]=time.time()
            if persist:
                draft_save(d)
        return last or {"ok":False,"description":"Media delivery failed."}
    payload=publish_payload(d,target,count_value=next_count)
    if not payload:return {"ok":False,"description":"Nothing to deliver."}
    # Delivery destination is authoritative at publish time. Never let a
    # draft/preview payload's chat_id accidentally override the selected target.
    method, data = payload
    target = str(target).strip()
    if method == "sendMediaSequence":
        data = dict(data)
        data["chat_id"] = target
    else:
        data = dict(data)
        data["chat_id"] = target
    payload = (method, data)
    pid=str(d.get("id") or "")
    # Preview belongs to the admin's Builder chat, never the destination and
    # never the numeric user ID by accident.
    if refresh_preview:
        preview_chat_id=int(preview_chat_id or uid)
        _builder_preview_refresh(uid,preview_chat_id,d)
    source=_builder_preview_record(uid,pid)
    print(f"POST DELIVERY START uid={uid} draft={pid} target={target!r} method={method}", flush=True)
    # User deliveries can keep using copyMessage, but Group/Channel deliveries
    # must use the explicit publish payload so Telegram receives the stored
    # custom-emoji entities and button icon_custom_emoji_id directly.
    # This avoids destination-side copy behavior dropping Premium Emojis.
    # Each destination is delivered from its explicit payload.
    method,data=payload
    if method=="sendMediaSequence":
        results=[]
        for item in list(data.get("items") or []):
            method_i=str(item.get("method") or "")
            field={"sendPhoto":"photo","sendVideo":"video","sendAnimation":"animation","sendAudio":"audio","sendVoice":"voice","sendDocument":"document"}.get(method_i)
            if not field or not item.get("media"): continue
            payload_i={"chat_id":target,field:str(item["media"])}
            if item.get("caption") is not None: payload_i["caption"]=str(item.get("caption") or "")
            if item.get("caption_entities"): payload_i["caption_entities"]=item["caption_entities"]
            if item.get("reply_markup"): payload_i["reply_markup"]=item["reply_markup"]
            result_i=_content_tg(method_i,payload_i)
            if not result_i.get("ok"): return result_i
            if payload_i.get("reply_markup"):
                delivered = result_i.get("result") or {}
                delivered_chat = delivered.get("chat") or {}
                delivered_chat_id = delivered_chat.get("id") or target
                _store_source_keyboard(delivered_chat_id, delivered.get("message_id"), payload_i["reply_markup"])
            results.append(result_i)
        if not results: return {"ok":False,"description":"Media delivery failed."}
        first_result=results[0]
        info=_delivery_record(uid,target,first_result.get("result") or {},str((data.get("items") or [{}])[0].get("method") or ""))
        if info:
            info["message_ids"]=[int((x.get("result") or {}).get("message_id") or 0) for x in results if (x.get("result") or {}).get("message_id")]
            d["last_delivery"]=info
        if update_count and next_count is not None: d["title_count"]=next_count
        d["updated_at"]=time.time()
        if persist:
            draft_save(d)
        return first_result
    result=_content_tg(method,data)
    if not result.get("ok"):
        print(f"POST DELIVERY FAILED uid={uid} draft={pid} target={target!r} method={method} error={result.get('description')}", flush=True)
    else:
        delivered_chat = (result.get("result") or {}).get("chat") or {}
        print(f"POST DELIVERY OK uid={uid} draft={pid} target={target!r} returned_chat={delivered_chat.get('id')} method={method}", flush=True)
    if result.get("ok"):
        delivered = result.get("result") or {}
        if data.get("reply_markup"):
            delivered_chat = delivered.get("chat") or {}
            delivered_chat_id = delivered_chat.get("id") or target
            _store_source_keyboard(delivered_chat_id, delivered.get("message_id"), data["reply_markup"])
        info=_delivery_record(uid,target,delivered,method)
        if info:
            d["last_delivery"]=info
        if update_count and next_count is not None:
            d["title_count"]=next_count
        d["updated_at"]=time.time()
        if persist:
            draft_save(d)
    return result

def _ephemeral_destination_error(target):
    info=tg("getChat",{"chat_id":target})
    if not info.get("ok"):
        return "Could not verify the destination for Ephemeral Buttons. Use Inline mode or check the bot's group access."
    chat_type=str((info.get("result") or {}).get("type") or "")
    if (info.get("result") or {}).get("is_direct_messages") or chat_type not in {"group","supergroup","private","channel"}:
        return "Ephemeral buttons are unavailable in channel direct messages."
    return None


def _execute_publish_confirmation(uid,chat_id,d):
    pending=_session(uid).get("confirm_pending") or {}
    targets=pending.get("targets") if isinstance(pending.get("targets"),list) else _destination_targets(d)
    targets=[x for x in targets if isinstance(x,dict) and _resolve_post_target(str(x.get("resolved") or x.get("id") or ""),"user" if x.get("type")=="user" else "chat")]
    if str(d.get("buttons_mode") or "inline").lower()=="ephemeral":
        for item in targets:
            target=str(item.get("resolved") or item.get("id") or "")
            error=_ephemeral_destination_error(target)
            if error:
                _clear_session(uid)
                return panel_send(uid,chat_id,error,[[btn("Switch to Inline",f"p_buttons_mode_toggle:{d['id']}",style="primary")],[btn("Back",f"p_open:{d['id']}")]])
    if not 1<=len(targets)<=10:
        _clear_session(uid); return panel_send(uid,chat_id,"Set between 1 and 10 valid destinations before publishing.",[[btn("Back",f"p_dest:{d['id']}")]])
    if not publish_payload(d,str(targets[0].get("resolved") or targets[0].get("id") or ""),preview=True):
        _clear_session(uid); return panel_send(uid,chat_id,"Nothing to deliver.",[[btn("Back",f"p_open:{d['id']}")]])
    # A single Publish action represents one post, even when delivered to
    # several destinations. Use the same count value for every destination
    # and advance the saved counter once if at least one delivery succeeds.
    title_template = _post_count_template(d)
    has_count_token = _post_count_token(title_template) is not None
    shared_count = _post_count_next_value(title_template, d.get("title_count") or 0) if has_count_token else None
    # Refresh the Builder preview once, then publish independent draft snapshots
    # concurrently so every selected destination receives the same payload at once.
    _builder_preview_refresh(uid, chat_id, d)
    def _deliver_target(item):
        target = str(item.get("resolved") or item.get("id") or "")
        draft_copy = copy.deepcopy(d)
        result = _publish_new(
            uid, draft_copy, target, preview_chat_id=chat_id,
            count_value=shared_count, update_count=False,
            refresh_preview=False, persist=False,
        )
        return target, result, draft_copy

    successes=[]; failures=[]; delivered_snapshots=[]
    with ThreadPoolExecutor(max_workers=min(8, len(targets)), thread_name_prefix="post-publish") as pool:
        futures=[pool.submit(_deliver_target, item) for item in targets]
        for future in futures:
            target, result, draft_copy = future.result()
            if result.get("ok"):
                successes.append(target)
                delivered_snapshots.append(draft_copy)
                log_activity(uid,"post_published",{"draft_id":d.get("id"),"target":target,"action":"new"})
            else:
                failures.append((target,str(result.get("description") or "Telegram rejected the Post.")[:240]))
    if delivered_snapshots:
        # Preserve the most recent delivery record without racing writes from
        # parallel workers against the same draft document.
        if delivered_snapshots[-1].get("last_delivery"):
            d["last_delivery"] = delivered_snapshots[-1]["last_delivery"]
        d["updated_at"] = time.time()
        if shared_count is not None:
            d["title_count"] = shared_count
        if not draft_save(d):
            print(f"POST COUNT/DELIVERY SAVE FAILED uid={uid} draft={d.get('id')}", flush=True)
    _clear_session(uid)
    if not failures:
        result = builder(chat_id, 0, d)
        send(chat_id, f"✨ Published to {len(successes)} destinations.")
        return result
    summary=f"Delivered to {len(successes)} of {len(targets)} destinations.\n\nFailed:\n"+"\n".join(f"<code>{_html_escape(t)}</code>: {_html_escape(err)}" for t,err in failures)
    return send(chat_id, summary)

# ---------------------------------------------------------------------------
# Callback dispatcher: only B2 root/features exist here.
# ---------------------------------------------------------------------------
def _handle_buttons_mode_toggle(uid,chat_id,message_id,data):
    parts = data.split(":")
    pid=parts[1];d=draft_load(pid,uid)
    if not d:return None
    mode=str(d.get("buttons_mode") or "inline").lower()
    if data.startswith("p_buttons_set:") and len(parts)==3 and parts[2] in ("inline","ephemeral"):
        new_mode = parts[2]
    elif data.startswith("p_buttons_mode_toggle:"):
        new_mode = "inline" if mode=="ephemeral" else "ephemeral"
    else:
        return buttons_menu(chat_id,message_id,d)
    d["buttons_mode"]=new_mode;d["updated_at"]=time.time()
    if draft_save(d):
        return buttons_menu(chat_id,message_id,d)
    edit(chat_id,message_id,"Could not change button mode. Please try again.",[[btn("Back",f"p_buttons:{pid}")]])
    return None


def callback(cq):
    message = cq.get("message") or {}
    uid = int((cq.get("from") or {}).get("id") or 0)
    chat = message.get("chat") or {}
    cid = int(chat.get("id") or 0)
    data = str(cq.get("data") or "")
    if data.startswith(("ep:", "alarm_", "preview_noop")) or cid != uid or not uid:
        return _callback_impl(cq)
    mid = int(message.get("message_id") or 0)
    active = _active_panel_for_chat(cid)
    if active and mid and active[1] != mid and not data.startswith(("anime:", "animeT:", "auto:", "change:", "copyq:")):
        answer(cq.get("id"), "This page has expired.", True)
        return
    old = getattr(TG_LOCAL, "private_uid", None)
    TG_LOCAL.private_uid = uid
    try:
        if data.startswith("as:"):
            from features import auto_settings
            return auto_settings.callback(sys.modules[__name__], cq)
        if data.startswith("copyq:"):
            _feature_panel_call(_forward_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS)
            return
        if data.startswith("rm:"):
            if is_admin(uid) and chat.get("type") == "private":
                replace_media.callback(sys.modules[__name__], uid, mid, data)
            return
        if data in {"root", "settings", "ui:exit"}:
            if is_admin(uid):
                _cancel_user_feature_workflows(uid, cid, skip_auto=data == "settings")
            if data == "ui:exit":
                cq = dict(cq, data=PAGE_PARENTS.get(cid, "root"))
                data = cq["data"]
            PAGE_PARENTS.pop(cid, None)
            if data == "root":
                DIRECT_PAGES.pop(cid, None)
        elif data.startswith(("admin_feature:", "settings_feature:")) or data in {"post", "font", "users", "nonuser_message"}:
            parent = "settings" if (data.startswith("settings_feature:") or
                "BOT SETTINGS" in str(message.get("text") or "").upper() or
                DIRECT_PAGES.get(cid) == "BOTSETTINGS") else PAGE_PARENTS.get(cid, "root")
            PAGE_PARENTS[cid] = parent
        return _callback_impl(cq)
    finally:
        TG_LOCAL.menu_task_mid = None
        TG_LOCAL.private_uid = old


def _callback_impl(cq):
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    cid = int((message.get("chat") or {}).get("id") or 0)
    mid = int(message.get("message_id") or 0)
    data = str(cq.get("data") or "")
    if _ongoing_feature and data.startswith("ongoing:"):
        try:
            if _feature_panel_call(_ongoing_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS, answer):
                return
        except Exception as ongoing_callback_exc:
            print(f"ONGOING CALLBACK ERROR uid={uid}: {ongoing_callback_exc}", flush=True)
            traceback.print_exc()
            answer(cq.get("id"), "Could not process this setting.", True)
            return
    if _allpromo_feature and data.startswith("allpromo:"):
        try:
            if _feature_panel_call(_allpromo_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS, answer):
                return
        except Exception as allpromo_callback_exc:
            print(f"ALLPROMO CALLBACK ERROR uid={uid}: {allpromo_callback_exc}", flush=True)
            traceback.print_exc()
            answer(cq.get("id"), "Could not process this action.", True)
            return
    if _addadmin_feature and data.startswith("addadmin_"):
        try:
            if _feature_panel_call(_addadmin_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS, answer):
                return
        except Exception as addadmin_callback_exc:
            print(f"ADDADMIN CALLBACK ERROR uid={uid}: {addadmin_callback_exc}", flush=True)
            traceback.print_exc()
            answer(cq.get("id"), "Could not process this confirmation.", True)
            return
    if _session(uid).get("flow") == "details":
        _finish_details_workflow(uid, cid)
    if _fake_feature:
        try:
            if _feature_panel_call(_fake_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS):
                return
        except Exception as fake_callback_exc:
            print(f"FAKE CALLBACK ERROR uid={uid}: {fake_callback_exc}", flush=True)
            traceback.print_exc()
            answer(cq.get("id"), "Could not process this confirmation.", True)
            return

    # The webhook fast-path answers the callback before this function runs.
    # Do not perform DB/network work before that acknowledgement.
    if data == "preview_noop":
        return
    if data.startswith("ep:"):
        _handle_ephemeral_button_callback(cq)
        return
    if data.startswith("alarm_uploaded:"):
        callback_token=data.split(":",1)[1]
        if not is_admin(uid) or not supabase:
            answer(cq.get("id"),"Not authorized.",True)
            return
        deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
        record=deliveries.find_one({"callback_token":callback_token,"recipient_id":int(uid),"pending":True})
        if record:
            delivery_key=str(record.get("delivery_key") or "")
            deliveries.update_one(
                {"delivery_key":delivery_key,"pending":True},
                {"$set":{"pending":False,"acknowledged_at":datetime.now(timezone.utc)},
                 "$unset":{"snoozed_until":""}},
            )
            old_mid=int(record.get("message_id") or 0)
            if old_mid:
                tg("deleteMessage",{"chat_id":int(record.get("chat_id") or cid),"message_id":old_mid})
            answer(cq.get("id"),"Uploaded.")
        else:
            answer(cq.get("id"),"Reminder already cleared.")
        return
    if data.startswith("alarm_snooze:"):
        callback_token=data.split(":",1)[1]
        if not is_admin(uid) or not supabase:
            answer(cq.get("id"),"Not authorized.",True)
            return
        deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
        record=deliveries.find_one({"callback_token":callback_token,"recipient_id":int(uid),"pending":True})
        if not record:
            answer(cq.get("id"),"Reminder already cleared.",True)
            return
        delivery_key=str(record.get("delivery_key") or "")
        now=datetime.now(timezone.utc)
        due=now+timedelta(minutes=30)
        task_key="alarm_snooze_"+hashlib.sha1((delivery_key+":"+str(int(now.timestamp()))).encode("utf-8")).hexdigest()[:24]
        try:
            changed=deliveries.update_one(
                {"delivery_key":delivery_key,"callback_token":callback_token,"pending":True},
                {"$set":{
                    "pending":False,
                    "snoozed_until":due,
                    "snooze_requested_at":now,
                    "snooze_count":int(record.get("snooze_count") or 0)+1,
                }},
            )
            if getattr(changed,"modified_count",0)!=1:
                answer(cq.get("id"),"Reminder already handled.",True)
                return
            _scheduled_task_queue.enqueue(
                supabase.db,task_key,"alarm_snooze",
                {"delivery_key":delivery_key,"chat_id":int(record.get("chat_id") or uid)},
                available_at=due,
            )
            SCHEDULED_TASK_WAKE.set()
            old_mid=int(record.get("message_id") or mid or 0)
            if old_mid:
                deleted=tg("deleteMessage",{"chat_id":int(record.get("chat_id") or cid),"message_id":old_mid})
                if not deleted.get("ok"):
                    print(f"ALARM SNOOZE: old alert cleanup failed key={delivery_key}: {deleted.get('description')}",flush=True)
            print(f"ALARM SNOOZE QUEUED key={delivery_key} due={due.isoformat()} task={task_key}",flush=True)
            answer(cq.get("id"),"Snoozed for 30 minutes.")
        except Exception as exc:
            deliveries.update_one(
                {"delivery_key":delivery_key,"pending":False,"snoozed_until":due},
                {"$set":{"pending":True},"$unset":{"snoozed_until":""}},
            )
            print(f"ALARM SNOOZE ERROR uid={uid}: {exc}",flush=True)
            answer(cq.get("id"),"Could not snooze this reminder.",True)
        return
    if data.startswith("alarm_dismiss:"):
        answer(cq.get("id"),"Dismissed.")
        tg("editMessageText",{"chat_id":cid,"message_id":mid,"text":"Reminder dismissed."})
        return
    if _scan_feature:
        try:
            if _feature_panel_call(_scan_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS):
                return
        except Exception as scan_exc:
            print(f"SCAN CALLBACK ERROR uid={uid}: {scan_exc}", flush=True)
            traceback.print_exc()
            return
    if _auto_feature:
        try:
            if _feature_panel_call(_auto_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS):
                return
        except Exception as auto_callback_exc:
            print(f"AUTO CALLBACK ERROR uid={uid}: {auto_callback_exc}", flush=True)
            traceback.print_exc()
            return
    if _change_feature:
        try:
            if _feature_panel_call(_change_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS):
                return
        except Exception as change_exc:
            print(f"CHANGE CALLBACK ERROR uid={uid}: {change_exc}", flush=True)
            traceback.print_exc()
            return
    if _anime_feature:
        try:
            if _feature_panel_call(_anime_feature, "handle_callback", cq, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"ANIME CALLBACK ERROR uid={uid}: {exc}", flush=True)
            traceback.print_exc()
    # Feature confirmations are handled before the general panel/access flow.
    if not has_access(uid):
        # Non-user notices belong in private chat only, never in groups/channels.
        callback_message = cq.get("message") or {}
        if uid and str((callback_message.get("chat") or {}).get("type") or "") == "private":
            _send_nonuser_message(uid)
        return
    if not is_admin(uid):
        touch_user(uid)
        log_activity(uid, "callback", {"action": data.split(":",1)[0]})
    if data == "settings":
        _builder_preview_clear(uid)
        settings_menu(uid, cid, mid)
        return
    if data.startswith("settings_feature:"):
        feature_key = data.split(":", 1)[1].strip().lower()
        direct_settings_callbacks = {
            "post": "post", "font": "font", "alarms": "alarms",
            "access": "users", "nonuser_message": "nonuser_message",
        }
        if feature_key in direct_settings_callbacks:
            data = direct_settings_callbacks[feature_key]
        elif feature_key == "export":
            if is_admin(uid):
                _export_database_data(uid, cid)
            else:
                answer(cq.get("id"), "Not authorized.", True)
            return
        else:
            data = "admin_feature:" + feature_key
    if data.startswith("admin_feature:"):
        # Starting another menu feature supersedes the one-shot /fake batch too.
        if _fake_feature:
            try:
                _feature_panel_call(_fake_feature, "cleanup_transients", tg, uid)
            except Exception as fake_cleanup_exc:
                print(f"FAKE FEATURE CANCEL ERROR uid={uid}: {fake_cleanup_exc}", flush=True)
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True)
            return
        feature_name = data.split(":", 1)[1].strip().lower()
        if feature_name != "details" and _session(uid).get("flow") == "details":
            _clear_session(uid)
            _dismiss_native_reply_keyboard(cid)
        command_for_feature = {
            "copy": "/copy_messages",
            "extract": "/extract",
            "anime": "/anime",
            "change": "/change",
            "scan": "/replace_links",
            "fake": "/fake_buttons",
        }.get(feature_name)
        if feature_name == "drafts":
            drafts_menu(cid, mid, uid)
            return
        if feature_name == "edit":
            _open_edit(uid, cid, mid)
            return
        if feature_name == "details":

            _set_session(uid, {"flow": "details", "step": "select"})
            tg("sendMessage", {"chat_id": cid, "text": "Choose a type, then select a Telegram user, bot, channel or group.", "reply_markup": _details_keyboard()})
            return
        if not command_for_feature:
            return
        # Keep the active panel message ID and edit it in place. Feature-specific
        # prompts are transient; the root panel is not replaced by a callback.
        _clear_session(uid)
        if command_for_feature in {"/change", "/anime", "/copy_messages"}:
            TG_LOCAL.menu_task_mid = mid
        fake_message = {
            "message_id": 0,
            "date": int(time.time()),
            "chat": {"id": int(cid), "type": "private"},
            "from": {"id": int(uid), "is_bot": False},
            "text": command_for_feature,
        }
        handled = False
        try:
            if feature_name in {"forward", "copy"} and _forward_feature:
                handled = bool(_feature_panel_call(_forward_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
            elif feature_name == "extract" and _extract_feature:
                handled = bool(_feature_panel_call(_extract_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
            elif feature_name == "fake" and _fake_feature:
                handled = bool(_feature_panel_call(_fake_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
            elif feature_name == "anime" and _anime_feature:
                handled = bool(_feature_panel_call(_anime_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
            elif feature_name == "change" and _change_feature:
                handled = bool(_feature_panel_call(_change_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
            elif feature_name == "scan" and _scan_feature:
                handled = bool(_feature_panel_call(_scan_feature, "handle_message", fake_message, tg, is_admin, ADMIN_IDS))
        except Exception as feature_exc:
            print(f"ADMIN FEATURE BUTTON ERROR feature={feature_name} uid={uid}: {feature_exc}", flush=True)
            traceback.print_exc()
        if not handled:
            panel_send(uid, cid, f"{feature_name.upper()} feature could not be started. Use /{feature_name} or check the service logs.", [[btn("Back", "root")]])
        return
    # Stay on the same preview across every Builder subpage.
    if data in {"root", "post", "post_drafts", "font", "post_new", "post_import"}:
        _builder_preview_clear(uid)
    if not (
        data == "p_title_emojis"
        or data.startswith("p_title_emojipack:")
        or data.startswith("p_publish_confirm:")
        or data.startswith("p_confirm_save:")
        or data.startswith("p_confirm_action:")
        or data.startswith("p_delete_confirm:")
        or data.startswith("p_delivery_new:")
        or data.startswith("p_delivery_confirm_new:")
    ):
        _clear_session(uid)
    if mid:
        active = _active_panel_for_chat(cid)
        title_panel = _title_emoji_panel_get(uid)
        if title_panel and int(mid) == int(title_panel):
            pass
        elif active and active[1] != mid:
            return
        else:
            _remember_panel(uid, cid, mid)
        # Only title/button-text editing is allowed to keep a second temporary
        # Emoji panel. Any other navigation removes that temporary panel.
        if title_panel and int(mid) != int(title_panel) and not data.startswith("p_title_emojipack:"):
            _title_emoji_panel_clear(uid, cid)

    if data.startswith("p_title_emojis:"):
        pid = data.split(":", 1)[1]
        d = draft_load(pid, uid)
        if d:
            title_emoji_panel(uid, cid, d)
        return
    if data.startswith("p_title_emojipack:"):
        parts = data.split(":")
        if len(parts) != 4:
            return
        pid, key = parts[1], parts[2]
        try:
            page = int(parts[3])
        except ValueError:
            page = 1
        d = draft_load(pid, uid)
        if not d:
            _title_emoji_panel_clear(uid, cid)
            return
        slug, pack = _emoji_pack_from_callback_key(_emoji_packs(), key)
        if slug and isinstance(pack, dict):
            title_emoji_pack_detail(uid, cid, d, slug, pack, page)
        return
    if data == "nonuser_message":
        if not is_admin(uid):
            return
        current,_current_entities=_nonuser_message_payload()
        _prompt(uid, "admin", "nonuser", mid=mid)
        edit(
            cid, mid,
            _page_text("nonuser_message", **{"Current Message":_render_custom_entities_for_ui(current,_current_entities)}),
            [[btn("Back", "root")]],
        )
        return
    if data == "emoji_packs" or data == "emoji_pack_add" or data.startswith(("emoji_pack:", "emoji_pack_view:", "emoji_pack_remove:", "emoji_pack_remove_confirm:", "emoji_pack_noop:")):
        emoji_packs_menu(cid, mid); return

    if data == "users":
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        users_menu(cid, mid); return
    if data == "public_toggle":
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        enabled=not _public_mode()
        if _save_setting("public_mode",enabled,uid) and _sync_public_mode_users(enabled):
            users_menu(cid,mid)
        else:
            edit(cid,mid,"Pᴜʙʟɪᴄ Mᴏᴅᴇ ᴄᴏᴜʟᴅ ɴᴏᴛ ʙᴇ sᴀᴠᴇᴅ.",[[btn("Back","users")]])
        return
    if data == "users_add":
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        users_add_menu(cid, mid); return
    if data == "users_add_id":
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        _prompt(uid, "users", "add", mid=mid)
        edit(cid, mid, "➕ ADD USER\n\nSend the numeric Telegram User ID.", [[btn("Back", "users_add")]])
        return
    if data == "users_active":
        if not is_admin(uid): return
        users_state_menu(cid,mid,True); return
    if data == "users_blocked":
        if not is_admin(uid): return
        users_state_menu(cid,mid,False); return
    if data == "users_list":
        if not is_admin(uid): return
        users_state_menu(cid,mid,True); return
    if data.startswith("user_open:"):
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        user_details_menu(cid, mid, int(data.split(":",1)[1])); return
    if data.startswith("user_block_confirm:"):
        if not is_admin(uid): return
        target=int(data.split(":",1)[1]); row=_user_row(target)
        if not row or row.get("is_root_admin"): return users_list_menu(cid,mid)
        name=" ".join(x for x in [row.get("first_name"),row.get("last_name")] if x) or str(target)
        edit(cid,mid,f'<tg-emoji emoji-id="5879896690210639947">🗑</tg-emoji> Cᴏɴғɪʀᴍ Bʟᴏᴄᴋ\n━━━━━━━━━━━━━━━━━━\n\nBʟᴏᴄᴋ <code>{_html_escape(name)}</code> (<code>{target}</code>)?\n\nUѕᴇʀ Dᴀᴛᴀ Wɪʟʟ Rᴇᴍᴀɪɴ Sᴀᴠᴇᴅ.',[[btn("Block",f"user_block:{target}",style="danger")],[btn("Cancel",f"user_open:{target}",style="primary")]])
        return
    if data.startswith("user_block:"):
        if not is_admin(uid): return
        target=int(data.split(":",1)[1])
        ok,err=block_user_access(uid,target)
        if ok:user_details_menu(cid,mid,target)
        else:edit(cid,mid,"❌ "+str(err),[[btn("Back","users")]])
        return
    if data.startswith("user_unblock:"):
        if not is_admin(uid): return
        target=int(data.split(":",1)[1])
        _duration_prompt(cid,mid,target,"unblock","users_blocked")
        return
    if data.startswith("user_extend:"):
        if not is_admin(uid): return
        target=int(data.split(":",1)[1])
        _duration_prompt(cid,mid,target,"extend","user_open:"+str(target))
        return
    if data.startswith("user_activity:"):
        if not is_admin(uid):            answer(cq.get("id"), "Not authorized.", True); return
        user_activity_menu(cid, mid, int(data.split(":",1)[1])); return
    if data.startswith("user_drafts:"):
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        user_drafts_menu(cid, mid, int(data.split(":",1)[1])); return
    if data.startswith("user_remove_confirm:"):
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        user_remove_confirm(cid, mid, int(data.split(":",1)[1])); return
    if data.startswith("user_remove:"):
        if not is_admin(uid):
            answer(cq.get("id"), "Not authorized.", True); return
        target = int(data.split(":",1)[1])
        ok, err = remove_user_access(uid, target)
        if ok:
            users_list_menu(cid, mid)
        else:
            edit(cid, mid, f"❌ {err}", [[btn("Back", "users")]])
        return
    if data == "root":
        admin_root(cid, mid, is_admin(uid)); return
    if data in {"alarms", "alarm_widget"}:
        answer(cq.get("id"), "Alarms and reminders have been removed.", True)
        return
    if data == "font":
        font_menu(cid, mid, 1); return
    if data.startswith("font_style:"):
        sid = data.split(":",1)[1]
        if sid in dict(FONT_STYLES):
            font_prompt(uid, cid, mid, sid)
        return
    if data == "post":
        post_menu(cid, mid); return
    if data.startswith("p_import:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid,uid)
        if d:
            if str(d.get("rich_title_format") or "").lower() in {"html","markdown"} and (d.get("rich_title_content") or d.get("rich_title_title_html")):
                edit(cid,mid,"Rich Post mode is active. Switch to normal Title mode before importing to avoid overwriting Rich content.",[[btn("Back",f"p_open:{pid}")]])
                return
            _prompt(uid, "post_import", "source", mid=mid, pid=pid)
            edit(cid, mid, "IMPORT INTO THIS POST\n━━━━━━━━━━━━━━━━━━\n\nForward the source post to replace text, media, and supported buttons. Name and destination stay unchanged.", [[btn("Cancel", f"p_open:{pid}", style="danger")]])
        return
    if data == "post_widget":
        if is_admin(uid) and uid == cid and (message.get("chat") or {}).get("type") == "private":
            _prompt(uid, "widget", "html", mid=mid)
            edit(cid, mid, "HTML WIDGET\n\nSend HTML text or a UTF-8 .html file to create a protected widget here in your private chat.",
                 [[btn("Back", "post")]])
        return
    if data == "post_import":
        _prompt(uid, "post_import", "source", mid=mid)
        edit(cid, mid, "IMPORT EXISTING POST\n━━━━━━━━━━━━━━━━━━\n\nForward the original post to import its text, media, and supported buttons.", [[btn("Cancel", "post", style="danger")]])
        return
    if data == "post_new":
        # Persist the draft as soon as the user starts creating it. If they
        # leave before entering a name, the draft still exists and can be resumed.
        d = new_draft(uid)
        if not draft_save(d):
            edit(cid, mid, "❌ Could not create the Post because draft storage failed. Please try again.", [[btn("Back", "post")]])
            return
        _prompt(uid, "post_new", "name", mid=mid, pid=d["id"])
        edit(cid, mid, '<tg-emoji emoji-id="5210683855702354045">🖋</tg-emoji> NAME\n\nSᴇᴛ ᴛʜᴇ Pᴏsᴛ Nᴀᴍᴇ.', [[btn("Back", "post")]])
        return
    if data == "post_drafts":
        drafts_menu(cid, mid, uid); return
    if data.startswith("p_open:"):
        pid = str(data.split(":",1)[1] or "")
        d = draft_load(pid, uid)
        # Recover a valid draft if the short-lived cache contains a stale miss.
        if not d:
            for candidate in _drafts_load(uid):
                if str(candidate.get("id") or "") == pid:
                    d = candidate
                    with CACHE_LOCK:
                        DRAFT_CACHE[_owner_data_cache_key(pid, uid)] = (time.time(), copy.deepcopy(d))
                    break
        if d:
            # Refresh destination labels only when the user explicitly opens
            # the draft; publish/preview/builder refreshes reuse saved labels.
            _destination_resolve_names(d, refresh=True)
            # Keep the existing panel message in place. Only /command entry
            # points are allowed to create a fresh panel; opening a saved draft
            # must not delete and recreate the current panel.
            active = _active_panel_for_chat(cid)
            panel_mid = int(active[1]) if active and int(active[0]) == int(uid) else int(mid or 0)
            _builder_preview_refresh(uid, cid, d)
            return builder(cid, panel_mid or None, d)
        drafts_menu(cid, mid, uid)
        return
    if data.startswith("p_name:"):
        pid=data.split(":",1)[1]; d=draft_load(pid, uid)
        if d:
            _prompt(uid,"post","name",mid=mid,pid=pid,return_cb=f"p_open:{pid}")
            edit(cid,mid,_page_text("post_name_prompt",**{"Post Name":d.get("name") or "—"}),[[btn("Back",f"p_open:{pid}")]])
        return
    if data.startswith("p_templates:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            rows=[[btn("Save Current as Template",f"p_template_save:{pid}")]]
            for item in _templates_load(uid)[:18]:
                tid=str(item.get("id") or "")
                label=str(item.get("name") or "Post Template")[:42]
                if tid:rows.append([btn(label,f"p_template_apply:{pid}:{tid}")])
            rows.append([btn("Back",f"p_open:{pid}",style="primary")])
            edit(cid,mid,"POST TEMPLATES\n━━━━━━━━━━━━━━━━━━\n\nSave this Post's content, media and button layout as a reusable template, or tap a saved template to apply it to the current draft.",rows)
        return
    if data.startswith("p_template_save:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            label=str(d.get("name") or d.get("title") or "Post Template").strip()[:60]
            tid=_template_save(d,uid,label)
            if tid:
                send(cid, "✨ Template saved. The current draft remains unchanged.")
            else:
                edit(cid,mid,"The template could not be saved. Check the database connection.",[[btn("Back",f"p_templates:{pid}")]])
        return
    if data.startswith("p_template_apply:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid,tid=parts[1],parts[2];d=draft_load(pid,uid)
        if d:
            if _template_apply(d,uid,tid):
                builder(cid,mid,d)
            else:
                edit(cid,mid,"The template could not be applied or is unavailable.",[[btn("Back",f"p_templates:{pid}")]])
        return
    if data.startswith("p_duplicate:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d and not d.get("edit_target"):
            clone=copy.deepcopy(d)
            clone["id"]=new_draft(uid)["id"]
            clone["created_by"]=int(uid)
            clone["created_at"]=time.time()
            clone["updated_at"]=time.time()
            clone["target"]="";clone["target_type"]="";clone["target_link"]=""
            clone.pop("last_delivery",None);clone.pop("edit_target",None)
            clone["title_count"]=0
            if draft_save(clone):
                builder(cid,mid,clone)
            else:
                edit(cid,mid,"The Post could not be duplicated. Check draft storage.",[[btn("Back",f"p_open:{pid}")]])
        return
    if data.startswith("p_title_menu:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            title_text, rows = _post_title_menu(pid, d)
            edit(cid,mid,title_text,rows)
        return
    if data.startswith("p_title_format:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            _prompt(uid,"post","title",mid=mid,pid=pid,return_cb=f"p_open:{pid}")
            edit(cid,mid,"NORMAL TITLE\n\nSend your title. Telegram formatting and Premium Emoji entities are preserved.",[[btn("Back",f"p_title_menu:{pid}")]])
        return
    if data.startswith("p_rich_post:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            has_separate_media=bool(_media_items_get(d)) or bool((d.get("edit_target") or {}).get("has_media"))
            editor_base=str(WEBHOOK_URL or "").strip().rstrip("/")
            if has_separate_media:
                edit(cid,mid,"Remove the attached media before opening Virtual Editor.",[[btn("Remove Media",f"p_media_remove:{pid}",style="danger")],[btn("Back",f"p_title_menu:{pid}")]])
            elif editor_base.startswith("https://"):
                edit(cid,mid,"The Virtual Editor is ready. Open it using the button below.",[[btn("Open Virtual Editor",web_app=editor_base+"/post-editor?draft_id="+pid,emoji_key="6107391568757397054")],[btn("Back",f"p_title_menu:{pid}")]])
            else:
                edit(cid,mid,"The Render HTTPS URL is not configured for the Virtual Editor.",[[btn("Back",f"p_title_menu:{pid}")]])
        return
    if data.startswith("p_title:"):
        pid=data.split(":",1)[1]; d=draft_load(pid, uid)
        if d:
            _prompt(uid,"post","title",mid=mid,pid=pid,return_cb=f"p_open:{pid}")
            edit(cid,mid,_page_text("post_title_prompt",**{"Title":_render_custom_entities_for_ui(d.get("title") or "—",d.get("title_entities") or [])}),[[btn("Back",f"p_open:{pid}")]])
        return
    if data.startswith("p_style:") or data.startswith("p_style_set:"):
        # Legacy callback compatibility only. Post Style is permanently Normal.
        pid=data.split(":",1)[1] if ":" in data else ""
        d=draft_load(pid, uid) if pid else None
        if d:
            d["post_style"]="normal"
            d["updated_at"]=time.time()
            draft_save(d)
            _post_return(uid,cid,d,fallback=f"p_open:{pid}")
        return
    if data.startswith("p_pickmedia:"):
        _,pid,choice=data.split(":",2)
        d=draft_load(pid,uid)
        if d and choice in ("normal","embed"):
            if choice=="normal" and d.get("rich_title_content"):
                return edit(cid,mid,"Use a normal title before attaching a separate file.",[[btn("Back",f"p_media:{pid}")]])
            _open_media_prompt(uid,cid,mid,d,choice)
        return
    if data.startswith("p_embed:"):
        _, pid, action = data.split(":", 2)
        d = draft_load(pid, uid)
        if d and _set_embed_option(d, action):
            d["updated_at"] = time.time()
            if draft_save(d):
                _open_media_prompt(uid,cid,mid,d)
                _builder_preview_refresh(uid,cid,d)
            else:
                send(cid, "Could not save the image settings.")
        return
    if data.startswith("p_media:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid, uid)
        if d:
            answer(cq.get("id"), "")
            _clear_session(uid)
            _choose_post_media(uid,cid,mid,d)
        return
    if data.startswith("p_edit_cover:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            if _edit_video_item(d):
                _prompt(uid,"post","edit_cover",mid=mid,pid=pid,return_cb=f"p_open:{pid}")
                edit(cid,mid,"CHANGE VIDEO COVER\n\nSend a photo or image file. Choose Save Edit to change just the cover without editing the caption." if d.get("edit_target") else "Send the new video cover as a photo or image file.",[[btn("Back",f"p_open:{pid}")]])
        return
    if data.startswith("p_media_add:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            _prompt(uid,"post","media",mid=mid,pid=pid,return_cb=f"p_open:{pid}")
            edit(cid,mid,"➕ ADD MEDIA\n\nSend media one by one; use Back when finished.",[[btn("Back",f"p_media:{pid}")]])
        return
    if data.startswith("p_media_remove_menu:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            items=_media_items_get(d); rows=[]
            for i,item in enumerate(items):
                rows.append([btn(f"Remove #{i+1} • {str(item.get('type') or 'media').title()}",f"p_media_remove_one:{pid}:{i}")])
            rows.append([btn("Back",f"p_media:{pid}")]); edit(cid,mid,"REMOVE MEDIA\n\nSelect the media to remove.",rows)
        return
    if data.startswith("p_media_remove_one:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid=parts[1]; d=draft_load(pid,uid)
        if d:
            try: idx=int(parts[2])
            except ValueError:return
            items=_media_items_get(d)
            if 0 <= idx < len(items):
                _apply_post_action_without_confirmation(uid,cid,d,{"kind":"post_action","action":"media_remove_one","pid":pid,"media_index":idx,"return_cb":f"p_media:{pid}"})
        return
    if data.startswith("p_media_replace_menu:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            items=_media_items_get(d); rows=[]
            for i,item in enumerate(items):
                rows.append([btn(f"Replace #{i+1} • {str(item.get('type') or 'media').title()}",f"p_media_replace_one:{pid}:{i}")])
            rows.append([btn("Back",f"p_media:{pid}")]); edit(cid,mid,"REPLACE MEDIA\n\nSelect the media to replace.",rows)
        return
    if data.startswith("p_media_replace_one:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid=parts[1]; d=draft_load(pid,uid)
        if d:
            try: idx=int(parts[2])
            except ValueError:return
            if 0 <= idx < len(_media_items_get(d)):
                _prompt(uid,"post","media_replace",mid=mid,pid=pid,media_index=idx,return_cb=f"p_open:{pid}")
                edit(cid,mid,f"REPLACE MEDIA #{idx+1}\n\nSend the replacement media.",[[btn("Back",f"p_media:{pid}")]])
        return
    if data.startswith("p_media_layout:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            cur=_media_layout(d)
            rows=[[btn(("Auto • Selected" if cur=="auto" else "Auto"),f"p_media_layout_set:{pid}:auto")],[btn(("Album • Selected" if cur=="album" else "Album"),f"p_media_layout_set:{pid}:album")],[btn(("Separate • Selected" if cur=="separate" else "Separate"),f"p_media_layout_set:{pid}:separate")],[btn("Back",f"p_media:{pid}")]]
            edit(cid,mid,"MEDIA LAYOUT\n\nAuto uses Telegram defaults; Album groups media; Separate sends items individually.",rows)
        return
    if data.startswith("p_media_layout_set:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid,layout=parts[1],parts[2]; d=draft_load(pid,uid)
        if d and layout in {"auto","album","separate"}:
            d["media_layout"]=layout; d["updated_at"]=time.time()
            if draft_save(d):
                _post_return(uid,cid,d,fallback=f"p_media:{pid}")
        return
    if data.startswith("p_media_reorder:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            items=_media_items_get(d); rows=[]
            for i,item in enumerate(items):
                nav=[]
                if i>0: nav.append(btn("⬆️",f"p_media_move:{pid}:{i}:up"))
                if i<len(items)-1: nav.append(btn("⬇️",f"p_media_move:{pid}:{i}:down"))
                if nav: rows.append([btn(f"#{i+1} {str(item.get('type') or 'media').title()}",f"p_media:{pid}")]+nav)
            rows.append([btn("Back",f"p_media:{pid}")]); edit(cid,mid,"REORDER MEDIA\n\nChoose an item to move up or down.",rows)
        return
    if data.startswith("p_media_move:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1]; d=draft_load(pid,uid)
        if d:
            try: idx=int(parts[2])
            except ValueError:return
            items=_media_items_get(d); ni=idx-1 if parts[3]=="up" else idx+1
            if 0<=idx<len(items) and 0<=ni<len(items):
                items[idx],items[ni]=items[ni],items[idx]; d["media_items"]=items; d["media"]=copy.deepcopy(items[0]); d["updated_at"]=time.time()
                if draft_save(d): _post_return(uid,cid,d,fallback=f"p_media:{pid}")
        return
    if data.startswith("p_media_remove:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d: _apply_post_action_without_confirmation(uid,cid,d,{"kind":"post_action","action":"media_remove","pid":pid,"return_cb":f"p_open:{pid}"})
        return
    if data.startswith("p_emojis:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid, uid)
        if d: post_emojis_menu(cid,mid,d,1)
        return
    if data.startswith("p_emojipack:"):
        parts=data.split(":")
        if len(parts)!=4: return
        pid,key=parts[1],parts[2]
        try: page=int(parts[3])
        except ValueError: page=1
        d=draft_load(pid,uid)
        if not d:
            post_menu(cid,mid); return
        packs=_emoji_packs()
        slug,pack=_emoji_pack_from_callback_key(packs,key)
        if not slug or not isinstance(pack,dict):
            post_emojis_menu(cid,mid,d,1); return
        post_emoji_pack_detail(cid,mid,d,slug,pack,page)
        return
    if data.startswith("p_btn_links:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            items=_button_items_get(d)
            if not items:
                edit(cid,mid,"No buttons are added to this Post yet.",[[btn("Back",f"p_open:{pid}")]])
            else:
                label=str(items[0].get("text") or "Button")[:80]
                prompt_result=send(cid,f"Set new link for Button 1: {label}\nSend a URL (https://, http://, or tg://).")
                prompt_mid=int((prompt_result.get("result") or {}).get("message_id") or 0) if prompt_result.get("ok") else 0
                _prompt(uid,"post_bulk_button_links","link",mid=mid,pid=pid,button_index=0,prompt_mid=prompt_mid)
                edit(cid,mid,f"BUTTON LINKS\n\nSend a new URL for each of {len(items)} buttons; other settings stay unchanged.",[[btn("Cancel",f"p_open:{pid}",style="danger")]])
        return
    if data.startswith("p_btn_import:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid,uid)
        if d:
            _prompt(uid, "post_import_buttons", "source", mid=mid, pid=pid)
            edit(cid, mid, "IMPORT BUTTONS\n━━━━━━━━━━━━━━━━━━\n\nForward a post with inline buttons to import supported settings; draft text and media stay unchanged.", [[btn("Cancel", f"p_buttons:{pid}", style="danger")]])
        return
    if data.startswith(("p_buttons_set:","p_buttons_mode_toggle:","p_buttons_rich_toggle:")):
        _handle_buttons_mode_toggle(uid,cid,mid,data)
        return
    if data.startswith("p_buttons:"):
        d=draft_load(data.split(":",1)[1], uid)
        if d:
            _builder_preview_refresh(uid,cid,d)
            buttons_menu(cid,mid,d)
        return
    if data.startswith("p_button_format:"):
        parts=data.split(":");pid=parts[1] if len(parts)>1 else "";d=draft_load(pid,uid)
        if d:
            if len(parts)==2:button_rows_menu(cid,mid,d)
            elif len(parts)==3:button_format_menu(cid,mid,d,int(parts[2]))
        return
    if data.startswith("p_button_format_set:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1]
        try:ri,fmt=int(parts[2]),int(parts[3])
        except ValueError:return
        d=draft_load(pid,uid)
        if d:_apply_post_action_without_confirmation(uid,cid,d,{"kind":"post_action","action":"row_format_set","pid":pid,"row_index":ri,"button_format":fmt,"return_cb":f"p_button_format:{pid}:{ri}"})
        return
    if data.startswith("p_btn_add:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:
            _prompt(uid,"post","button_add",mid=mid,pid=pid,row=0,return_cb=f"p_buttons:{pid}")
            edit(cid,mid,"BUTTON TEXT\n\nSend button text; premium emoji is optional.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        return
    if data.startswith("p_btn_edit:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            if i is not None:button_settings_menu(cid,mid,d,i)
        return
    if data.startswith("p_btn_response_format:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            button=_button_get(d,i) if i is not None else None
            if button is not None:
                current=str(button.get("response_format") or "plain").lower()
                formats=("plain","html","markdown")
                button["response_format"]=formats[(formats.index(current) + 1) % len(formats)] if current in formats else "plain"
                d["updated_at"]=time.time()
                if draft_save(d):button_settings_menu(cid,mid,d,i)
                else:edit(cid,mid,"Could not save this setting. Try again.",[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
        return
    if data.startswith("p_btn_ephemeral_replace:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            button=_button_get(d,i) if i is not None else None
            if button is not None:
                button["replace_callback_query_message"]=not bool(button.get("replace_callback_query_message"))
                d["updated_at"]=time.time()
                if draft_save(d):button_settings_menu(cid,mid,d,i)
                else:edit(cid,mid,"Could not save this setting. Try again.",[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
        return
    if data.startswith("p_btn_response:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            if i is not None:
                _prompt(uid,"post","button_response",mid=mid,pid=pid,row=parts[2],button=parts[3],button_index=i,return_cb=f"p_btn_edit:{pid}:i:{i}")
                response_format=str(_button_get(d,i).get("response_format") or "plain").upper()
                edit(cid,mid,"EPHEMERAL RESPONSE ("+response_format+")\n\nSend the private message shown after this button is pressed. HTML and Markdown formats are sent as Rich Messages. Send None to clear it. Maximum 4096 characters.",[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
        return
    if data.startswith("p_btn_text:") or data.startswith("p_btn_link:") or data.startswith("p_btn_copy:"):
        kind=data.split(":",1)[0];parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            if i is not None:
                step={"p_btn_text":"button_edit","p_btn_link":"button_link","p_btn_copy":"button_copy"}[kind]
                _prompt(uid,"post",step,mid=mid,pid=pid,row=parts[2],button=parts[3],button_index=i,return_cb=f"p_btn_edit:{pid}:i:{i}")
                if step=="button_edit":edit(cid,mid,_page_text("button_edit_prompt",**{"Current Button":str(_button_get(d,i).get("text") or "—")}),[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
                elif step=="button_link":edit(cid,mid,"BUTTON LINK\n\nSend a URL, or None to remove it.",[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
                else:edit(cid,mid,"BUTTON COPY\n\nSend the exact text to copy (1–256 characters).",[[btn("Back",f"p_btn_edit:{pid}:i:{i}")]])
        return
    if data.startswith(("p_btn_emoji:", "p_be_pick:", "p_be_set:", "p_be_clear:")):
        parts=data.split(":")
        if len(parts)>=4:
            d=draft_load(parts[1],uid)
            if d:
                i=_button_index_from_ref(d,parts[2],parts[3])
                if i is not None: button_settings_menu(cid,mid,d,i)
        return
    if data.startswith("p_btn_remove:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            if i is not None:
                _button_remove(d,i);d["updated_at"]=time.time()
                if draft_save(d):_post_return(uid,cid,d,fallback=f"p_buttons:{pid}")
                else:panel_send(uid,cid,"Fᴀɪʟᴇᴅ to remove the Button.",[[btn("Back",f"p_buttons:{pid}",style="primary")]])
        return
    if data.startswith("p_all_color:"):
        pid=data.split(":",1)[1];d=draft_load(pid,uid)
        if d:post_all_colour_menu(cid,mid,d)
        return
    if data.startswith("p_all_color_set:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid,style=parts[1],parts[2];d=draft_load(pid,uid)
        if d:
            if style not in {"none","primary","success","danger"}:return
            items=_button_items_get(d)
            if not items:
                edit(cid,mid,"No buttons are added to this Post yet.",[[btn("Back",f"p_buttons:{pid}")]])
                return
            for item in items:
                if style=="none":item.pop("style",None)
                else:item["style"]=style
            d["button_default_style"]=style
            d["updated_at"]=time.time()
            _button_state_sync(d)
            if draft_save(d):
                _builder_preview_refresh(uid,cid,d)
                _post_return(uid,cid,d,fallback=f"p_buttons:{pid}",return_cb=f"p_buttons:{pid}")
            else:
                edit(cid,mid,"Could not save button style. Please try again.",[[btn("Back",f"p_buttons:{pid}")]])
        return
    if data.startswith("p_color:"):
        d=draft_load(data.split(":",1)[1],uid)
        if d:colour_menu(cid,mid,d)
        return
    if data.startswith("p_btn_color:") or data.startswith("p_color_pick:"):
        parts=data.split(":")
        if len(parts)!=4:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3])
            if i is not None:colour_picker(cid,mid,d,i,(f"p_btn_edit:{pid}:i:{i}" if data.startswith("p_btn_color:") else f"p_color:{pid}"))
        return
    if data.startswith("p_color_set:"):
        parts=data.split(":")
        if len(parts)!=5:return
        pid=parts[1];d=draft_load(pid,uid)
        if d:
            i=_button_index_from_ref(d,parts[2],parts[3]);style=parts[4]
            if i is not None:_apply_post_action_without_confirmation(uid,cid,d,{"kind":"post_action","action":"color_set","pid":pid,"row":"i","button":i,"style":style,"return_cb":f"p_btn_edit:{pid}:i:{i}"})
        return
    if data.startswith("p_dest:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid, uid)
        if d:
            state=_session(uid); state["active_destination_draft"]=str(pid); _set_session(uid,state)
            destination_menu(cid,mid,d)
        return
    if data.startswith("p_dest_remove:"):
        parts=data.split(":")
        if len(parts)!=3:return
        pid=parts[1]; d=draft_load(pid,uid)
        if d:
            try:index=int(parts[2])
            except Exception:return
            targets=_destination_targets(d)
            if not 0<=index<len(targets):return destination_menu(cid,mid,d)
            if targets[index]["type"]=="channel" and str(targets[index]["id"])==_FIXED_POST_DESTINATION_ID:
                return destination_menu(cid,mid,d)
            targets.pop(index); _destination_sync_legacy(d,targets); d["updated_at"]=time.time()
            if draft_save(d):destination_menu(cid,mid,d)
            else:edit(cid,mid,"<b><u>SAVE FAILED</u></b>\n\n<i>The destination list was not changed.</i>",[[btn("Back",f"p_dest:{pid}")]])
        return
    if data.startswith("p_dest_type:"):
        parts=data.split(":",2)
        if len(parts)!=3:return
        pid,dtype=parts[1],parts[2]
        d=draft_load(pid,uid)
        if d:
            state=_session(uid); state["active_destination_draft"]=str(pid); _set_session(uid,state)
            destination_menu(cid,mid,d,show_picker=False)
            _start_destination_picker(uid,cid,pid,dtype,mid)
        return
    if data.startswith("p_preview:"):
        d=draft_load(data.split(":",1)[1], uid)
        if d: preview(uid,cid,d,mid)
        return
    if data.startswith("p_confirm_save:"):
        pid=data.split(":",1)[1]
        state=_session(uid)
        pending=state.get("confirm_draft")
        if isinstance(pending,dict) and str(pending.get("id"))==str(pid):
            pending["updated_at"]=time.time()
            if draft_save(pending):
                log_activity(uid,"draft_updated",{"draft_id":pid,"step":str(state.get("confirm_step") or "")})
                panel_id=state.get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1]
                _post_return(uid,cid,pending,fallback=f"p_open:{pid}")
            else:
                _clear_session(uid)
                send(cid,"Draft could not be saved.")
        return
    if data.startswith("p_confirm_action:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d: _execute_post_action_confirmation(uid,cid,d)
        return
    if data.startswith("p_delivery_new:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            resolved=_resolve_post_target(str(d.get("target") or ""),str(d.get("target_type") or ""))
            if resolved:
                state=_session(uid)
                state["confirm_pending"]={"kind":"publish","pid":pid,"target":str(d.get("target") or ""),"resolved_target":resolved,"targets":[{"type":str(d.get("target_type") or "channel"),"id":str(d.get("target") or ""),"resolved":resolved}],"delivery_action":"new"}
                _set_session(uid,state)
                _execute_publish_confirmation(uid,cid,d)
        return
    if data.startswith("p_delivery_confirm_new:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            pending=_session(uid).get("confirm_pending") or {}
            if pending.get("kind")=="publish" and str(pending.get("pid"))==str(pid):
                _execute_publish_confirmation(uid,cid,d)
        return
    if data.startswith("p_publish_confirm:"):
        pid=data.split(":",1)[1]
        d=draft_load(pid,uid)
        pending=_session(uid).get("confirm_pending") or {}
        if d and pending.get("kind")=="publish" and str(pending.get("pid"))==str(pid):
            _execute_publish_confirmation(uid,cid,d)
        return
    if data.startswith(("p_edit_cancel:", "p_edit_back:")):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            with EDIT_DRAFTS_LOCK:
                EDIT_DRAFTS.pop((int(uid),str(pid)),None)
            _clear_session(uid)
            _builder_preview_clear(uid, pid)
            _open_edit(uid, cid, mid)
            if data.startswith("p_edit_cancel:"):
                send(cid,"Edit cancelled. The original post was not changed.")
        return
    if data.startswith("p_edit_save:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid); target=(d or {}).get("edit_target") or {}
        if not d or not target:
            send(cid,"Edit session expired. Send /edit again."); return
        if str(d.get("buttons_mode") or "inline").lower()=="ephemeral":
            error=_ephemeral_destination_error(target.get("chat_id"))
            if error:
                send(cid,error)
                return
        built=publish_payload(d,target.get("chat_id"))
        if str(d.get("buttons_mode") or "inline").lower()=="ephemeral" and not built:
            send(cid,"Could not prepare Ephemeral buttons because their action store is unavailable. The original post is unchanged.")
            return
        reply_markup=(built[1].get("reply_markup") or {}) if built and isinstance(built,tuple) else {}
        title=str(d.get("title") or "")
        entities=_entity_payload(d.get("title_entities") or [])
        media_items=_media_items_get(d)
        target_has_media=bool(target.get("has_media"))
        if len(media_items) > 1 or ((media_items or target_has_media) and len(title) > 1024):
            send(cid, "A single edit needs one media item and a caption of at most 1,024 characters.")
            return
        if _rich_requested(d) and not built:
            send(cid, "The Rich Message could not be prepared. Your original post is unchanged.")
            return
        if media_items:
            item=media_items[0]
            media_type=str(item.get("type") or "").lower()
            if media_type not in {"photo","video","animation","audio","document"}:
                send(cid,"Could not edit original post: this media type cannot be edited in place. The original post is unchanged.")
                return
            current_file_id=str(item.get("file_id") or "")
            original_file_id=str(d.get("edit_original_media_file_id") or "")
            cover_file_id=str(d.get("edit_cover_file_id") or "")
            original_cover_file_id=str(d.get("edit_original_cover_file_id") or "")
            is_video_media = bool(_edit_video_item(d))
            if cover_file_id and not is_video_media:
                send(cid, "The selected media is no longer a video. Reopen /edit.")
                return
            cover_changed=bool(cover_file_id and cover_file_id != original_cover_file_id)
            # If the media file and cover are unchanged, edit only caption/buttons.
            # This avoids replacing media when the user only changes the caption.
            media_unchanged=bool(original_file_id and current_file_id==original_file_id)
            if media_unchanged and not cover_changed:
                payload={"chat_id":target["chat_id"],"message_id":target["message_id"],"caption":title[:1024],"caption_entities":entities}
                if reply_markup: payload["reply_markup"]=reply_markup
                result=tg("editMessageCaption",payload)
            else:
                media_payload={"type":("video" if is_video_media and cover_changed else media_type),"media":current_file_id}
                if is_video_media and cover_file_id:
                    media_payload["cover"]=cover_file_id
                media_payload["caption"]=title[:1024]
                if entities: media_payload["caption_entities"]=entities
                payload={"chat_id":target["chat_id"],"message_id":target["message_id"],"media":media_payload}
                if reply_markup: payload["reply_markup"]=reply_markup
                if cover_changed:
                    if media_unchanged:
                        if d.get("edit_original_above"):
                            media_payload["show_caption_above_media"]=True
                        if d.get("edit_original_spoiler"):
                            media_payload["has_spoiler"]=True
                        if d.get("edit_original_markup") and d.get("edit_button_snapshot")==_edit_button_snapshot(d):
                            payload["reply_markup"]=d["edit_original_markup"]
                    result=_edit_video_cover(payload, item, d.get("edit_cover_document"))
                else:
                    result=tg("editMessageMedia",payload)
        elif built and built[0]=="sendRichMessage":
            payload={"chat_id":target["chat_id"],"message_id":target["message_id"],"rich_message":built[1].get("rich_message")}
            if reply_markup: payload["reply_markup"]=reply_markup
            result=tg("editMessageText",payload)
        elif target_has_media:
            payload={"chat_id":target["chat_id"],"message_id":target["message_id"],"caption":title[:1024],"caption_entities":entities}
            if reply_markup: payload["reply_markup"]=reply_markup
            result=tg("editMessageCaption",payload)
        else:
            payload={"chat_id":target["chat_id"],"message_id":target["message_id"],"text":title,"entities":entities}
            if built and built[0]=="sendMessage" and built[1].get("link_preview_options"):
                payload.update(text=built[1]["text"],link_preview_options=built[1]["link_preview_options"])
            if reply_markup: payload["reply_markup"]=reply_markup
            result=tg("editMessageText",payload)
        description=str(result.get("description") or "")
        print(f"EDIT POST SAVE uid={uid} target_chat={target.get('chat_id')} target_mid={target.get('message_id')} has_media={bool(media_items)} api_ok={bool(result.get('ok'))} description={description[:300]!r}",flush=True)

        # /edit must preserve the original Telegram message ID. Never publish a
        # replacement message or delete the original when an in-place edit fails.
        if result.get("ok") or "message is not modified" in description.lower():
            with EDIT_DRAFTS_LOCK:
                EDIT_DRAFTS.pop((int(uid),str(pid)),None)
            _clear_session(uid)
            _builder_preview_clear(uid, pid)
            _open_edit(uid, cid, mid)
            send(cid,"✨ Original post edited successfully." if result.get("ok") else "Original post already has these exact contents; no changes were needed.")
        else:
            # Keep the edit draft and its target so the user can correct/retry;
            # never report success or discard the recovery path after a failed API call.
            lowered_description=description.lower()
            if "message_id_invalid" in lowered_description or "message to edit not found" in lowered_description:
                send(cid,"Telegram could not find the original channel post. The post may have been deleted, or the link/message ID may be invalid. Send the correct channel post link and try again. Your edit draft is preserved; the original post was not changed.")
            else:
                send(cid,"Could not edit original post: "+str(description or "Telegram rejected the edit")[:300]+". Your edit session is preserved; fix the issue and press Save again.")
        return
    if data.startswith("p_publish:"):
        d=draft_load(data.split(":",1)[1], uid)
        if d:
            _builder_preview_refresh(uid,cid,d)
            publish(uid,cid,d)
        return
    if data.startswith("p_delete:"):
        pid=data.split(":",1)[1]; d=draft_load(pid,uid)
        if d:
            if draft_delete(pid,uid):
                _draft_panel_delete_refs(uid,pid)
                log_activity(uid,"draft_deleted",{"draft_id":pid})
                _clear_session(uid)
                post_menu(cid,mid)
            else:
                panel_send(uid,cid,"<tg-emoji emoji-id=\"5210952531676504517\">❌</tg-emoji> Fᴀɪʟᴇᴅ to delete the Draft.",[[btn("Back",f"p_open:{pid}",style="primary")]])
        return
    if data.startswith("p_delete_confirm:"):
        pid=data.split(":",1)[1]
        if draft_delete(pid,uid):
            _draft_panel_delete_refs(uid, pid)
            log_activity(uid,"draft_deleted",{"draft_id":pid})
            _clear_session(uid)
            post_menu(cid,mid)
        else:
            panel_send(uid,cid,"<tg-emoji emoji-id=\"5210952531676504517\">❌</tg-emoji> Fᴀɪʟᴇᴅ to delete the Draft.",[[btn("Back",f"p_open:{pid}",style="primary")]])
        return


# ---------------------------------------------------------------------------
# Updates / webhook
# ---------------------------------------------------------------------------
# Optional feature handlers are isolated so one optional module cannot
# prevent the core bot from starting.
try:
    from features import anime as _anime_feature
except Exception as _anime_import_error:
    _anime_feature = None
    print(f"ANIME FEATURE IMPORT ERROR: {_anime_import_error}", flush=True)

try:
    from features import forward as _forward_feature
except Exception as _forward_import_error:
    _forward_feature = None
    print(f"FORWARD FEATURE IMPORT ERROR: {_forward_import_error}", flush=True)

try:
    from features import fake as _fake_feature
except Exception as _fake_import_error:
    _fake_feature = None
    print(f"FAKE FEATURE IMPORT ERROR: {_fake_import_error}", flush=True)

try:
    from features import extract as _extract_feature
except Exception as _extract_import_error:
    _extract_feature = None
    print(f"EXTRACT FEATURE IMPORT ERROR: {_extract_import_error}", flush=True)

try:
    from features import change as _change_feature
except Exception as _change_import_error:
    _change_feature = None
    print(f"CHANGE FEATURE IMPORT ERROR: {_change_import_error}", flush=True)

try:
    from features import auto as _auto_feature
    if supabase:
        _auto_feature.configure_storage(supabase.raw_db)
    _auto_feature.set_caption_engine(
        _caption_parse_input, _caption_build_formats, _caption_html_escape,
        _CAPTION_FAKE_BUTTONS, _caption_build_season_message,
        _caption_build_episode_message,
    )
except Exception as _auto_import_error:
    _auto_feature = None
    print(f"AUTO FEATURE IMPORT ERROR: {_auto_import_error}", flush=True)

try:
    from features import addadmin as _addadmin_feature
except Exception as _addadmin_import_error:
    _addadmin_feature = None
    print(f"ADDADMIN FEATURE IMPORT ERROR: {_addadmin_import_error}", flush=True)

try:
    from features import scan as _scan_feature
except Exception as _scan_import_error:
    _scan_feature = None
    print(f"SCAN FEATURE IMPORT ERROR: {_scan_import_error}", flush=True)

try:
    from features import ongoing as _ongoing_feature
except Exception as _ongoing_import_error:
    _ongoing_feature = None
    print(f"ONGOING FEATURE IMPORT ERROR: {_ongoing_import_error}", flush=True)

try:
    from features import allpromo as _allpromo_feature
except Exception as _allpromo_import_error:
    _allpromo_feature = None
    print(f"ALLPROMO FEATURE IMPORT ERROR: {_allpromo_import_error}", flush=True)

if _forward_feature:
    try:
        _forward_feature.set_source_markup_lookup(_lookup_source_keyboard)
        _forward_feature.set_source_markup_range_lookup(_lookup_source_keyboards)
    except Exception as _keyboard_lookup_error:
        print(f"SOURCE KEYBOARD LOOKUP SETUP ERROR: {_keyboard_lookup_error}", flush=True)


if _ongoing_feature:
    try:
        _ongoing_feature.set_source_markup_lookup(_lookup_source_keyboard)
        if supabase:
            _ongoing_feature.set_settings_collection(supabase.raw_db["ongoing_settings"])
    except Exception as _ongoing_setup_error:
        print(f"ONGOING FEATURE STORAGE SETUP ERROR: {_ongoing_setup_error}", flush=True)


if _scan_feature:
    try:
        _scan_feature.set_source_markup_lookup(_lookup_source_keyboard)
        _scan_feature.set_retry_transport(tg)
        if supabase:
            _scan_feature.set_storage(supabase.db)
    except Exception as _scan_keyboard_error:
        print(f"SCAN FEATURE STORAGE/RETRY SETUP ERROR: {_scan_keyboard_error}", flush=True)


def _cancel_user_feature_workflows(uid, chat_id=None, notify=False, skip_auto=False, explicit=False):
    """Clear every feature's transient state before a different command starts."""
    uid = int(uid or 0)
    synthetic = {
        "message_id": 0,
        "from": {"id": uid},
        "chat": {"id": int(chat_id or uid), "type": "private"},
        "text": "/cancel",
        "superseding_workflow": not (notify or explicit),
    }

    def quiet_tg(method, payload=None):
        if method in {"deleteMessage", "deleteMessages"}:
            return tg(method, payload)
        if method == "sendMessage" and isinstance(payload, dict):
            markup = payload.get("reply_markup") or {}
            if isinstance(markup, dict) and markup.get("remove_keyboard"):
                pending = getattr(TG_LOCAL, "pending_command", None)
                if pending:
                    pending["dismiss_keyboard"] = True
                else:
                    _dismiss_native_reply_keyboard(uid)
        return {"ok": True, "description": "Superseded workflow cleanup"}

    replace_media.clear(uid)
    for feature in (_fake_feature, _scan_feature, _forward_feature, _extract_feature, _anime_feature,
                    _change_feature, _auto_feature, _ongoing_feature, _allpromo_feature, _addadmin_feature):
        if skip_auto and feature is _auto_feature:
            continue
        handler = getattr(feature, "handle_message", None) if feature else None
        if not callable(handler):
            continue
        try:
            handler(synthetic, tg if notify else quiet_tg, is_admin, ADMIN_IDS)
        except _ProcessCancelled:
            raise
        except Exception as exc:
            print(f"WORKFLOW CANCEL CLEANUP ERROR uid={uid}: {type(exc).__name__}: {exc}", flush=True)

    _clear_session(uid)
    with EDIT_DRAFTS_LOCK:
        for key in [key for key in EDIT_DRAFTS if int(key[0]) == uid]:
            EDIT_DRAFTS.pop(key, None)


PROMPT_COMMANDS = {
    "/caption", "/copy_messages", "/allpromo", "/extract", "/change", "/auto",
    "/add_admin", "/replace_links", "/details", "/anime", "/fake_buttons",
    "/ongoing", "/set_ongoing", "/export", "/done", "/cancel", "/stop", "/reset",
}


def _open_edit(uid, cid, mid=None):
    _set_session(uid, {"flow": "edit", "step": "source"})
    text = ("EDIT POST\n\nForward the original post directly from its source channel. "
            "The bot needs Edit Messages permission in that channel.")
    if mid:
        return edit(cid, mid, text, [[btn("Back", "root")]], uid=uid)
    return command_panel_send(uid, cid, text)


def _forwarded(msg):
    return bool(msg.get("forward_origin") or msg.get("forward_from_chat") or msg.get("forward_date"))


def _in_workflow(uid):
    if _session(uid).get("flow"):
        return True
    return any(uid in getattr(module, "_STATES", {}) for module in (
        replace_media, _fake_feature, _scan_feature, _forward_feature, _extract_feature,
        _anime_feature, _change_feature, _auto_feature, _ongoing_feature,
        _allpromo_feature, _addadmin_feature) if module)


def process_message(msg):
    uid = int((msg.get("from") or {}).get("id") or 0)
    chat = msg.get("chat") or {}
    if not uid or chat.get("type") != "private" or uid != int(chat.get("id") or 0):
        return _process_message_impl(msg)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") and not _forwarded(msg) else ""
    if command == "/copy_message":
        command = "/copy_messages"
        msg = dict(msg, text=command)
    if command in {"/admin", "/owner"} or (command and not is_admin(uid) and command != "/start"):
        return
    if command and command not in OWNER_COMMANDS:
        return
    before = getattr(TG_LOCAL, "pending_command", None)
    old = getattr(TG_LOCAL, "private_uid", None)
    TG_LOCAL.private_uid = uid
    mid = int(msg.get("message_id") or 0)
    try:
        TG_LOCAL.opening_feature = bool(command and command != "/done")
        if command:
            TG_LOCAL.pending_command = {"uid": uid, "deferred": {mid} if mid else set(),
                                        "prompt_first": command in PROMPT_COMMANDS,
                                        "continuation": command == "/done"}
        elif mid and uid not in replace_media._STATES and _in_workflow(uid) and not any(
                uid in getattr(mod, "_STATES", {}) for mod in
                (_auto_feature, _anime_feature, _ongoing_feature, _forward_feature, _allpromo_feature)):
            # Source messages still needed by copyMessage stay with their owning workflow.
            _track_transient(uid, mid)
        editor = _session(uid) if not command else {}
        if command == "/auto_settings" or (editor.get("flow") == "auto_settings" and editor.get("waiting")):
            from features import auto_settings
            return auto_settings.message(sys.modules[__name__], msg, command)
        if not command and is_admin(uid) and _session(uid).get("flow") == "widget":
            return _send_widget(uid, msg)
        if not command and is_admin(uid) and replace_media.receive(sys.modules[__name__], uid, msg):
            return
        return _process_message_impl(msg)
    finally:
        TG_LOCAL.opening_feature = False
        TG_LOCAL.pending_command = before
        TG_LOCAL.private_uid = old


def _process_message_impl(msg):
    started_at = time.monotonic()
    uid=int((msg.get("from") or {}).get("id") or 0)
    cid=int((msg.get("chat") or {}).get("id") or 0)
    print(f"PROCESS MESSAGE START uid={uid} chat={cid}", flush=True)

    # Telegram pin-service notifications are noise: delete them immediately in every chat
    # where this bot has delete-message permission, including its own /caption pins.
    if msg.get("pinned_message"):
        service_mid = int(msg.get("message_id") or 0)
        if cid and service_mid:
            try:
                result = tg("deleteMessage", {"chat_id": cid, "message_id": service_mid})
                if not result.get("ok"):
                    print(f"PIN SERVICE MESSAGE DELETE FAILED chat={cid} mid={service_mid}: {result.get('description')}", flush=True)
            except Exception as exc:
                print(f"PIN SERVICE MESSAGE DELETE ERROR chat={cid} mid={service_mid}: {exc}", flush=True)
        return

    # Normalize only known Small Caps control words; arbitrary user content stays intact.
    normalized_control = _fontpost_normalize_control_text(msg.get("text"))
    if normalized_control != msg.get("text"):
        msg = dict(msg)
        msg["text"] = normalized_control

    # Cache channel-post inline keyboards as updates arrive. The Bot API has
    # no method to fetch markup for arbitrary historical channel messages.
    if _forward_feature:
        try:
            _forward_feature.cache_source_message(msg)
        except Exception as cache_exc:
            print(f"SOURCE KEYBOARD CACHE ERROR chat={cid}: {cache_exc}", flush=True)
    if str((msg.get("chat") or {}).get("type") or "") == "channel":
        _save_source_keyboard(msg)
    if _anime_feature and callable(getattr(_anime_feature, "handle_group_message", None)):
        try:
            if _anime_feature.handle_group_message(msg, tg, ADMIN_IDS):
                return
        except Exception as anime_group_exc:
            print(f"ANIME GROUP LINK CAPTURE ERROR chat={cid}: {type(anime_group_exc).__name__}: {anime_group_exc}", flush=True)
            traceback.print_exc()
    is_private_admin_input = (
        str((msg.get("chat") or {}).get("type") or "") == "private"
        and uid in ADMIN_IDS
        and is_admin(uid)
    )
    # New slash-command panels must appear before stale prompts are cleaned.
    incoming_text = str(msg.get("text") or "").strip()
    is_slash_command = incoming_text.startswith("/") and not _forwarded(msg)
    incoming_command = incoming_text.split(maxsplit=1)[0].split("@", 1)[0].lower() if is_slash_command else ""
    core_panel_commands = {"/start", "/commands", "/settings", "/post", "/font_changer", "/edit", "/alarms", "/reminders", "/export"}
    current_state = _session(uid)
    if is_private_admin_input and is_slash_command:
        if cid in PICKER_ANCHORS and incoming_command != "/done":
            _dismiss_native_reply_keyboard(cid)
        # Dismiss Details' native request keyboard before cancellation clears its
        # session; otherwise the later check no longer knows it was active.
        if current_state.get("flow") == "details" and incoming_command != "/details":
            _dismiss_native_reply_keyboard(cid)
        # /done is a workflow terminator, not a new workflow. Preserve the
        # active feature state so its own handler (scan/forward, etc.) can
        # finalize the collected messages. All other slash commands supersede
        # the current workflow and must clear its transient state first.
        if incoming_command != "/done":
            _cancel_user_feature_workflows(
                uid, cid,
                notify=False,
                skip_auto=(incoming_command in {"/auto", "/settings"}),
                explicit=incoming_command in {"/cancel", "/stop", "/reset"},
            )
            current_state = {}
    if is_private_admin_input:
        if incoming_command == "/replace_media":
            replace_media.start(sys.modules[__name__], uid)
            return
        if incoming_command in {"/cancel", "/stop", "/reset"}:
            send(cid, "✨ Process reset." if incoming_command == "/reset" else "✨ Process cancelled.")
            return
    # /caption is an isolated formatter; route it before other message consumers.
    if is_private_admin_input and (incoming_command == "/caption" or current_state.get("flow") == "caption"):
        try:
            if _caption_feature_handle(msg, uid, cid):
                return
        except Exception as caption_exc:
            print(f"CAPTION FEATURE ERROR uid={uid}: {type(caption_exc).__name__}: {caption_exc}", flush=True)
            traceback.print_exc()
            send(cid, "Caption processing failed. Please retry with Format 1.")
            _clear_session(uid)
        if incoming_command == "/caption":
            return
    # /ongoing owns its private message-then-link workflow and /set_ongoing settings.
    # Route it before other message consumers so the source post stays untouched.
    if _ongoing_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_ongoing_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as ongoing_exc:
            print(f"ONGOING FEATURE ERROR uid={uid} chat={cid}: {ongoing_exc}", flush=True)
            traceback.print_exc()
            if incoming_command in {"/ongoing", "/set_ongoing"}:
                try:
                    tg("sendMessage", {
                        "chat_id": cid,
                        "text": "<i>Could not start the ongoing feature. The error was logged.</i>",
                        "parse_mode": "HTML",
                    })
                except Exception:
                    pass

    # /allpromo owns a single-message broadcast to an explicit, unbounded chat-ID list.
    # Route it before other consumers so the chosen source message is copied exactly once.
    if _allpromo_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_allpromo_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as allpromo_exc:
            print(f"ALLPROMO FEATURE ERROR uid={uid} chat={cid}: {allpromo_exc}", flush=True)
            traceback.print_exc()
            if incoming_command == "/allpromo":
                try:
                    tg("sendMessage", {
                        "chat_id": cid,
                        "text": "<i>Could not start /allpromo. The error was logged; please try again.</i>",
                        "parse_mode": "HTML",
                    })
                except Exception:
                    pass

    # /fake_buttons is a dedicated one-shot forwarded-post workflow; route it before
    # other message consumers so forwarded channel posts cannot be swallowed.
    if _fake_feature:
        try:
            if _feature_panel_call(_fake_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as fake_exc:
            print(f"FAKE FEATURE ERROR uid={uid} chat={cid}: {fake_exc}", flush=True)
            traceback.print_exc()
            if incoming_command == "/fake_buttons":
                send(cid, "Could not start /fake_buttons. Please check the service logs.")

    if _scan_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_scan_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as scan_exc:
            print(f"SCAN FEATURE ERROR uid={uid}: {scan_exc}", flush=True)
            traceback.print_exc()
            if incoming_command == "/replace_links":
                send(cid, "Could not start /replace_links. The error was logged; please try again.")
                return
    if incoming_command == "/details":
        if str((msg.get("chat") or {}).get("type") or "") != "private" or not is_admin(uid):
            send(cid, "Use /details in the bot's private chat as an authorized admin.")
            return
        _set_session(uid, {"flow": "details", "step": "select"})
        tg("sendMessage", {"chat_id": cid, "text": "Choose a type, then select a Telegram user, bot, channel or group.", "reply_markup": _details_keyboard()})
        return
    if current_state.get("flow") == "details":
        shared_users = msg.get("users_shared") or {}
        shared_chat = msg.get("chat_shared") or {}
        # Remove only Telegram's "You shared..." service notification. Detail
        # result messages are intentionally not registered for transient cleanup.
        if shared_users or shared_chat:
            shared_mid = int(msg.get("message_id") or 0)
            if shared_mid:
                try:
                    tg("deleteMessage", {"chat_id": cid, "message_id": shared_mid})
                except Exception:
                    pass
        if shared_users.get("users") or shared_users.get("user_ids"):
            request_id = int(shared_users.get("request_id") or 0)
            # Telegram may return only user_ids in users_shared; resolve each
            # shared account through getChat when the Bot API permits it.
            shared_list = shared_users.get("users") or [
                {"user_id": shared_id} for shared_id in (shared_users.get("user_ids") or [])
            ]
            for shared_user in shared_list:
                if not isinstance(shared_user, dict):
                    continue
                shared_user = dict(shared_user)
                if not shared_user.get("first_name") and (shared_user.get("user_id") or shared_user.get("id")):
                    user_info = tg("getChat", {"chat_id": shared_user.get("user_id") or shared_user.get("id")})
                    if user_info.get("ok"):
                        shared_user.update(user_info.get("result") or {})
                if request_id == 78102:
                    shared_user["is_bot"] = True
                _send_details_user(cid, shared_user)
            _finish_details_workflow(uid, cid)
            return
        if shared_chat.get("chat_id"):
            req_id = int(shared_chat.get("request_id") or 0)
            _send_details_chat(cid, shared_chat, "channel" if req_id in {78103, 78105} else "group")
            _finish_details_workflow(uid, cid)
            return
    # /copy_messages owns its destination picker and first/last-message conversation.
    # Route it before other optional handlers so shared-chat service updates are
    # consumed by the matching active forward session.
    if _forward_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_forward_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"FORWARD FEATURE ERROR uid={uid} chat={cid}: {exc}", flush=True)
            traceback.print_exc()
            if is_slash_command and incoming_text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/copy_messages":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "Could not start /copy_messages. The error was logged; please try again shortly."})
                except Exception:
                    pass
    # /extract owns its private source-range forwarding workflow.
    if _extract_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_extract_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"EXTRACT FEATURE ERROR uid={uid} chat={cid}: {exc}", flush=True)
            traceback.print_exc()
            if is_slash_command and incoming_command == "/extract":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "<i>Could not start /extract. Please try again.</i>", "parse_mode": "HTML"})
                except Exception:
                    pass
    # /auto owns the complete Anime publishing pipeline; route it before the
    # legacy /anime and /change handlers so source messages stay with the job.
    if _auto_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_auto_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as auto_exc:
            print(f"AUTO FEATURE ERROR uid={uid} chat={cid}: {auto_exc}", flush=True)
            traceback.print_exc()
            if incoming_command == "/auto":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "Could not start /auto. The error was logged; please try again."})
                except Exception:
                    pass
    # /anime owns its private multi-post workflow and /cancel handling.
    if _anime_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_anime_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"ANIME FEATURE ERROR uid={uid} chat={cid}: {exc}", flush=True)
            traceback.print_exc()
            if is_slash_command and incoming_text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/anime":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "Could not start /anime. The error was logged."})
                except Exception:
                    pass
    # /change owns its command and its private multi-step conversation. Route it
    # before the core dispatcher, including slash commands used to start/cancel it.
    if is_slash_command and incoming_text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/change":
        print(f"CHANGE ROUTE CHECK uid={uid} chat={cid} module_loaded={_change_feature is not None} admin={is_admin(uid)} admin_ids_match={uid in ADMIN_IDS}", flush=True)
    if _change_feature and not (is_slash_command and incoming_command in core_panel_commands):
        try:
            if _feature_panel_call(_change_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"CHANGE ROUTE CRASH uid={uid} chat={cid}: {exc}", flush=True)
            traceback.print_exc()
            if is_slash_command and incoming_text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/change":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "⚠️ Could not start /change. The error was logged; please try again shortly."})
                except Exception:
                    pass
    # /add_admin owns its user and chat pickers; route shared-user/chat updates
    # before the generic share-notification cleanup below.
    if _addadmin_feature:
        try:
            if _feature_panel_call(_addadmin_feature, "handle_message", msg, tg, is_admin, ADMIN_IDS):
                return
        except Exception as exc:
            print(f"ADDADMIN FEATURE ERROR uid={uid} chat={cid}: {exc}", flush=True)
            traceback.print_exc()
            if incoming_command == "/add_admin":
                try:
                    tg("sendMessage", {"chat_id": cid, "text": "Could not start /add_admin. The error was logged; please try again."})
                except Exception:
                    pass

    if is_private_admin_input and incoming_command == "/done":
        send(cid, "There is no active selection to finish.")
        return
    # Delete Telegram share-service notifications for every picker type
    # (users, bots, channels, groups), not the actual /details result cards.
    if msg.get("chat_shared") or msg.get("users_shared"):
        try:
            tg("deleteMessage", {"chat_id": cid, "message_id": int(msg.get("message_id") or 0)})
        except Exception:
            pass
    # Root admins must never wait on the Supabase public-mode setting before
    # reaching /start or other admin commands. The admin check is local and
    # should bypass this database-backed gate entirely.
    if not is_admin(uid) and _public_mode():
        _ensure_public_user(uid,msg)
    if not has_access(uid):
        # Access-denied notices are strictly private-chat only.
        chat_type = str((msg.get("chat") or {}).get("type") or "")
        if chat_type == "private" and uid:
            response = _send_nonuser_message(uid)
            notice = int(((response or {}).get("result") or {}).get("message_id") or 0)
            if incoming_command == "/start" and notice and response.get("ok"):
                TG_LOCAL.pending_command = None
                _track_transient(uid, msg.get("message_id"))
                _cleanup_private_transient_messages(uid, uid, keep_ids=[notice])
        return
    touch_user(uid, _telegram_user(msg))
    edit_session=_session(uid)
    if edit_session.get("flow")=="edit" and edit_session.get("step")=="source" and not str(msg.get("text") or "").strip().lower().startswith("/"):
        incoming_content = str(msg.get("text") or msg.get("caption") or "")
        linked_target = None if _forwarded(msg) else _parse_channel_post_link(incoming_content)
        origin=msg.get("forward_origin") or {}
        origin_chat=origin.get("chat") or {}
        source_chat=origin_chat.get("id") or (msg.get("forward_from_chat") or {}).get("id")
        source_mid=origin.get("message_id") or msg.get("forward_from_message_id")
        # A direct post/link can identify the target even when Telegram does not
        # expose forward_origin. The message text/caption supplied by the admin
        # becomes the editable content; Telegram Bot API cannot fetch arbitrary
        # channel post contents from a t.me URL by itself.
        if linked_target:
            source_chat=linked_target["chat_id"]
            source_mid=linked_target["message_id"]
            # Link input is only a source locator; ignore all extra text in it.
            incoming_content = ""
            if not incoming_content and not extract_media(msg):
                edit_session["edit_source_link"]=linked_target
                _set_session(uid,edit_session)
                send(cid,"Channel post link received. Now send the post text/caption or forward the same post so I can load its content.")
                try: tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                except Exception: pass
                return
        elif not source_chat or not source_mid:
            saved_link = edit_session.get("edit_source_link") or {}
            if saved_link:
                source_chat=saved_link.get("chat_id")
                source_mid=saved_link.get("message_id")
            else:
                parsed = _parse_channel_post_link(incoming_content)
                if parsed:
                    edit_session["edit_source_link"]=parsed
                    _set_session(uid,edit_session)
                    send(cid,"Link received. Now send the post content or forward the same channel post so I can load its text, media, and buttons.")
                    try: tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                    except Exception: pass
                    return
        if not source_chat or not source_mid:
            send(cid,"I could not identify the source channel post. Send a valid channel post link together with its content, or forward the original post directly from the source channel.")
            return
        allowed, permission_error = _edit_source_permission(source_chat)
        if not allowed:
            _clear_session(uid)
            send(cid,"Cannot open the in-place editor: " + permission_error + " Use /edit with a channel post where the bot has Edit Messages permission.")
            return
        d=new_draft(uid); d["name"]="Edit Post"
        d["title"]=str(incoming_content or msg.get("text") or msg.get("caption") or "")
        d["title_entities"]=copy.deepcopy(msg.get("entities") or msg.get("caption_entities") or []) if not linked_target else []
        media=extract_media(msg)
        if media: d["media"]=media; d["media_items"]=[copy.deepcopy(media)]
        d["edit_original_media_type"]=str((media or {}).get("type") or "").lower()
        d["edit_original_media_file_id"]=str((media or {}).get("file_id") or "")
        d["edit_original_media_mime_type"]=str(((msg.get("document") or {}).get("mime_type") or "")).lower()
        video_payload=msg.get("video") or {}
        cover_sizes=video_payload.get("cover") or []
        original_cover=max(
            (item for item in cover_sizes if isinstance(item,dict) and item.get("file_id")),
            key=lambda item:int(item.get("width") or 0)*int(item.get("height") or 0),
            default=None,
        )
        if original_cover:
            d["edit_original_cover_file_id"]=str(original_cover.get("file_id") or "")
        # Import all button types exposed by Telegram's message payload.
        # URL/copy/style/custom-emoji metadata can be reconstructed; foreign
        # callback actions cannot be transferred to a different bot and become safe no-op buttons.
        source_rows, imported_buttons = _imported_buttons_from_message(msg)
        d["buttons"] = [
            [{"text": str(item.get("text") or "Button"), **({"url": str(item.get("url"))} if item.get("kind") == "url" and item.get("url") else {})}
             for item in row if item.get("kind") == "url" and item.get("url")]
            for row in (source_rows or [])
        ]
        d["buttons"] = [row for row in d["buttons"] if row] or [[]]
        d["button_items"] = copy.deepcopy(imported_buttons)
        d["button_row_formats"] = [max(1, min(5, len(row))) for row in (source_rows or [])] or [1]
        d["button_row_explicit"] = [True] * len(d["button_row_formats"])
        _button_state_sync(d)
        if media and _edit_video_item(d):
            d["edit_original_above"]=bool(msg.get("show_caption_above_media"))
            d["edit_original_spoiler"]=bool(msg.get("has_media_spoiler"))
            d["edit_original_markup"]=copy.deepcopy(msg.get("reply_markup"))
            d["edit_button_snapshot"]=_edit_button_snapshot(d)
        d["edit_target"]={"chat_id":str(source_chat),"message_id":int(source_mid),"has_media":bool(media)}
        if not draft_save(d):
            _clear_session(uid); send(cid,"Could not open edit builder because draft storage is unavailable."); return
        try:
            info=tg("getChat",{"chat_id":source_chat})
            d["edit_destination_name"]=str((info.get("result") or {}).get("title") or origin_chat.get("title") or source_chat)
        except Exception as exc:
            print(f"EDIT DESTINATION NAME LOOKUP ERROR chat={source_chat}: {exc}", flush=True)
            d["edit_destination_name"]=str(origin_chat.get("title") or source_chat)
        # Save again after resolving the destination name. Edit drafts are
        # cached by draft_save(), so saving only before getChat left the Builder
        # rendering "Unknown channel" when a later callback reloaded the draft.
        if not draft_save(d):
            _clear_session(uid)
            send(cid, "Could not save the edit session. Please forward the channel post again.")
            return
        try: tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
        except Exception: pass
        _clear_session(uid)
        builder(cid, None, d)  # The builder refreshes the preview once, after the panel.
        return
    state=_session(uid)
    picker=state.get("destination_picker") or {}
    picker_requests=state.get("destination_picker_requests") or {}
    message_text=str(msg.get("text") or "").strip().lower()
    if message_text=="back" and state.get("active_destination_draft"):
        pid=str(state.get("active_destination_draft") or "")
        try: tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
        except Exception: pass
        _clear_session(uid)
        tg("sendMessage",{"chat_id":cid,"text":"\u2063","reply_markup":{"remove_keyboard":True}})
        d=draft_load(pid,uid)
        if d:
            panel_mid=int((_active_panel_for_chat(cid) or (0,0))[1] or 0)
            _builder_preview_refresh(uid,cid,d)
            builder(cid,panel_mid,d)
        return
    if picker and message_text=="cancel":
        try: tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
        except Exception: pass
        pid=str(picker.get("pid") or "")
        panel_mid=int(picker.get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)
        _delete_destination_picker_prompts(uid, state)
        _clear_session(uid)
        tg("sendMessage",{"chat_id":cid,"text":"\u2063","reply_markup":{"remove_keyboard":True}})
        d=draft_load(pid,uid)
        if d: destination_menu(cid,panel_mid,d)
        return
    chat_shared=msg.get("chat_shared") or {}
    users_shared=msg.get("users_shared") or {}
    shared_chat_request=str(chat_shared.get("request_id") or "")
    shared_user_request=str(users_shared.get("request_id") or "")
    if shared_chat_request in picker_requests:
        picker=picker_requests[shared_chat_request]
    elif shared_user_request in picker_requests:
        picker=picker_requests[shared_user_request]
    if picker and int(picker.get("request_id") or picker.get("request_id", -1))==int(chat_shared.get("request_id") or -2) and chat_shared.get("chat_id"):
        pid=str(picker.get("pid") or "")
        d=draft_load(pid,uid)
        if not d:
            _destination_picker_error(uid,cid,picker,None,"This draft is no longer available. Open it again from Drafts.")
            return
        dtype=str(picker.get("type") or "channel")
        target=str(chat_shared.get("chat_id"))
        info=tg("getChat",{"chat_id":target})
        if not info.get("ok"):
            _destination_picker_error(uid,cid,picker,d,"Telegram could not access this chat: "+str(info.get("description") or "unknown error"))
            return
        chat=info.get("result") or {}
        expected="channel" if dtype=="channel" else "group"
        actual=str(chat.get("type") or "")
        valid=(actual=="channel") if expected=="channel" else (actual in {"group","supergroup"})
        if not valid:
            _destination_picker_error(uid,cid,picker,d,"That selection is not a "+expected+". Choose the correct type.")
            return
        bot_is_admin,permission_error=_destination_bot_is_admin(target)
        if not bot_is_admin:
            _destination_picker_error(uid,cid,picker,d,permission_error)
            return
        original=copy.deepcopy(d)
        title=str(chat.get("title") or chat.get("username") or target)
        ok,msg_text=_destination_add(d,dtype,target,title=title)
        if ok and draft_save(d):
            log_activity(uid,"destination_added",{"draft_id":pid,"type":dtype,"target":target})
            if state.get("destination_picker"):
                _delete_destination_picker_prompts(uid, state)
                _clear_session(uid)
            else:
                state.pop("destination_picker", None)
                state.pop("destination_picker_previous_prompt", None)
                state["active_destination_draft"] = pid
                _set_session(uid, state)
            panel_mid=int(picker.get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)
            destination_menu(cid,panel_mid,d)
        else:
            _destination_picker_error(uid,cid,picker,original,msg_text if not ok else "The destination could not be saved. Please try again.")
        return
    if picker and int(picker.get("request_id") or -1)==int(users_shared.get("request_id") or -2) and users_shared.get("users"):
        pid=str(picker.get("pid") or "")
        d=draft_load(pid,uid)
        if not d:
            _destination_picker_error(uid,cid,picker,None,"This draft is no longer available. Open it again from Drafts.")
            return
        selected=(users_shared.get("users") or [{}])[0]
        target=str(selected.get("user_id") or "")
        if not target:
            _destination_picker_error(uid,cid,picker,d,"Telegram did not return a valid user ID.")
            return
        probe=tg("sendChatAction",{"chat_id":target,"action":"typing"})
        if not probe.get("ok"):
            _destination_picker_error(uid,cid,picker,d,"This user has not started the bot or cannot be reached. Ask them to message the bot first.")
            return
        original=copy.deepcopy(d)
        user_name=" ".join(x for x in [selected.get("first_name"),selected.get("last_name")] if x).strip()
        user_name=user_name or ("@"+str(selected.get("username")) if selected.get("username") else target)
        ok,msg_text=_destination_add(d,"user",target,title=user_name)
        if ok and draft_save(d):
            log_activity(uid,"destination_added",{"draft_id":pid,"type":"user","target":target})
            if state.get("destination_picker"):
                _delete_destination_picker_prompts(uid, state)
                _clear_session(uid)
            else:
                state.pop("destination_picker", None)
                state.pop("destination_picker_previous_prompt", None)
                state["active_destination_draft"] = pid
                _set_session(uid, state)
            panel_mid=int(picker.get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)
            destination_menu(cid,panel_mid,d)
        else:
            _destination_picker_error(uid,cid,picker,original,msg_text if not ok else "The destination could not be saved. Please try again.")
        return
    # When the Post Builder destination picker is active, a forwarded message
    # with visible channel/group origin can select that chat without the picker.
    if state.get("active_destination_draft") and not chat_shared and not users_shared:
        forwarded_target=_forwarded_destination(msg)
        if forwarded_target:
            pid=str(state.get("active_destination_draft") or "")
            d=draft_load(pid,uid)
            picker_type=str((state.get("destination_picker") or {}).get("type") or "")
            if not d:
                _destination_picker_error(uid,cid,{"pid":pid},None,"This draft is no longer available. Open it again from Drafts.")
                return
            dtype=forwarded_target["type"]
            if picker_type and picker_type!=dtype:
                tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
                _destination_picker_error(uid,cid,picker_context,d,f"This is a {dtype}. Use the {picker_type} selector for this destination.")
                return
            info=tg("getChat",{"chat_id":forwarded_target["id"]})
            if not info.get("ok"):
                tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
                _destination_picker_error(uid,cid,picker_context,d,"Telegram could not access this forwarded chat: "+str(info.get("description") or "unknown error"))
                return
            resolved_chat=info.get("result") or {}
            actual_type=str(resolved_chat.get("type") or "")
            valid=(actual_type=="channel") if dtype=="channel" else actual_type in {"group","supergroup"}
            if not valid:
                tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
                _destination_picker_error(uid,cid,picker_context,d,"Telegram could not verify this as the selected channel/group type.")
                return
            bot_is_admin,permission_error=_destination_bot_is_admin(forwarded_target["id"])
            if not bot_is_admin:
                tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
                picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
                _destination_picker_error(uid,cid,picker_context,d,permission_error)
                return
            original=copy.deepcopy(d)
            title=str(resolved_chat.get("title") or forwarded_target.get("title") or forwarded_target["id"])
            ok,msg_text=_destination_add(d,dtype,forwarded_target["id"],title=title)
            tg("deleteMessage",{"chat_id":cid,"message_id":int(msg.get("message_id") or 0)})
            if ok and draft_save(d):
                log_activity(uid,"destination_added",{"draft_id":pid,"type":dtype,"target":forwarded_target["id"],"source":"forwarded_message"})
                if state.get("destination_picker"):
                    _delete_destination_picker_prompts(uid, state)
                    _clear_session(uid)
                else:
                    state.pop("destination_picker", None)
                    state.pop("destination_picker_previous_prompt", None)
                    state["active_destination_draft"] = pid
                    _set_session(uid, state)
                panel_mid=int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)
                destination_menu(cid,panel_mid,d,notice=title)
            else:
                picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
                _destination_picker_error(uid,cid,picker_context,original,msg_text if not ok else "The destination could not be saved. Please try again.")
            return
    if (chat_shared or users_shared) and state.get("active_destination_draft"):
        pid=str(state.get("active_destination_draft") or "")
        picker_context={"pid":pid,"panel_mid":int((state.get("destination_picker") or {}).get("panel_mid") or (_active_panel_for_chat(cid) or (0,0))[1] or 0)}
        _destination_picker_error(
            uid,cid,picker_context,draft_load(pid,uid),
            "Telegram's destination selection could not be matched to the active picker. Please select again."
        )
        return
    if users_shared.get("users"):
        for shared_user in users_shared.get("users") or []:
            if isinstance(shared_user, dict):
                _send_user_details(cid, shared_user, "users_shared")
        return
    text=str(msg.get("text") or "")
    command=text.split(maxsplit=1)[0].split("@",1)[0].lower() if text else ""
    if command in {"/start", "/commands", "/settings", "/post", "/font_changer", "/edit", "/alarms", "/reminders", "/export"}:
        print(f"PROCESS COMMAND uid={uid} command={command} elapsed={time.monotonic()-started_at:.2f}s", flush=True)
        log_activity(uid, "command", {"command": command}); _clear_session(uid)
        if command in {"/start", "/commands"}:
            root_admin = is_admin(uid)
            rows = root_menu_rows(root_admin)
            root_text = _page_text("admin_root" if root_admin else "user_root")
            command_panel_send(uid, cid, root_text, rows)
        elif command == "/settings":
            settings_menu(uid, cid)
        elif command == "/post":
            post_menu(cid, uid=uid)
        elif command == "/edit":
            _open_edit(uid, cid)
        elif command == "/font_changer":
            command_panel_send(uid,cid,_page_text("font_menu",**{"Font Count":len(FONT_STYLES)}),_font_keyboard(1))
        elif command in {"/alarms", "/reminders"}:
            tg("sendMessage", {"chat_id": cid, "text": "Alarms and reminders have been removed."})
        elif command == "/export":
            if is_admin(uid):
                _export_database_data(uid, cid)
            else:
                tg("sendMessage", {"chat_id": cid, "text": "Only an administrator can use this command."})
        return
    session=_session(uid)
    if not session or not session.get("flow") or not session.get("step"): return
    handle_admin_text(uid,cid,msg)

def _health_response():
    # A single bot identity is exposed for basic service diagnostics.
    return {"ok": True, "system": "Post", "bot_id": _telegram_bot_id() or None, "telegram_configured": bool(BOT_TOKEN), "admin_configured": bool(ADMIN_IDS), "database_configured": bool(supabase), "user_access_system": True, "public_mode": _public_mode()}, 200


def _post_editor_auth(init_data):
    """Validate Telegram Mini App initData and return its authenticated admin user."""
    if not BOT_TOKEN or not isinstance(init_data, str) or not init_data or len(init_data) > 8192:
        return None
    try:
        fields=dict(parse_qsl(init_data,keep_blank_values=True,strict_parsing=True))
        received_hash=str(fields.pop("hash","") or "")
        if not received_hash:
            return None
        check_string="\n".join(f"{key}={value}" for key,value in sorted(fields.items()))
        secret_key=hmac.new(b"WebAppData",BOT_TOKEN.encode("utf-8"),hashlib.sha256).digest()
        expected=hmac.new(secret_key,check_string.encode("utf-8"),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,received_hash):
            return None
        auth_date=int(fields.get("auth_date") or 0)
        now=int(time.time())
        if auth_date<=0 or auth_date>now+30 or now-auth_date>86400:
            return None
        user=json.loads(fields.get("user") or "{}")
        uid=int(user.get("id") or 0)
        if uid not in ADMIN_IDS:
            return None
        return uid
    except Exception:
        return None


def _export_json_default(value):
    """Convert MongoDB BSON values into lossless, readable JSON values."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return {"$binary_base64": base64.b64encode(bytes(value)).decode("ascii")}
    if hasattr(value, "binary") and value.__class__.__name__ == "ObjectId":
        return str(value)
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return str(value)


def _export_database_data(uid, chat_id):
    """Export every persisted draft and reminder directly from this bot's MongoDB."""
    if not is_admin(uid):
        return False
    if not supabase:
        tg("sendMessage", {"chat_id": chat_id, "text": "The database is currently unavailable. The export could not be created."})
        return False
    try:
        db = supabase.db
        # Read raw collections, not UI/cache projections, so every stored field survives.
        drafts = list(db["drafts"].find({}))
        reminders = list(db[_alarm_clock.COLLECTION].find({}))
        payload = {
            "export": {
                "format": "JSON",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "database": MONGODB_DATABASE,
                "source": "MongoDB",
            },
            "counts": {
                "drafts": len(drafts),
                "reminders": len(reminders),
                "total": len(drafts) + len(reminders),
            },
            "drafts": drafts,
            "reminders": reminders,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2, default=_export_json_default)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", prefix="post_export_", delete=False) as handle:
            handle.write(content)
            temp_path = handle.name
        try:
            with open(temp_path, "rb") as document:
                response = telegram_limits.post(_tg_session(),
                    f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                    data={"chat_id": str(chat_id), "parse_mode": "HTML", "caption": (
                        f"✨ <i>Database Export\nDrafts: {len(drafts)} | Reminders: {len(reminders)}</i>"
                    )},
                    files={"document": ("Post_Export.txt", document, "text/plain")},
                    timeout=(5.0, 60.0),
                )
            result = response.json()
            if not result.get("ok"):
                raise RuntimeError(str(result.get("description") or "Telegram document upload failed"))
            exported = int((result.get("result") or {}).get("message_id") or 0)
            pending = getattr(TG_LOCAL, "pending_command", None)
            if exported and pending and pending.get("prompt_first"):
                _retire_after_reply(uid, exported, pending, False)
            print(f"DATABASE EXPORT SUCCESS uid={uid} drafts={len(drafts)} reminders={len(reminders)} bytes={len(content.encode('utf-8'))}", flush=True)
            return True
        finally:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    except Exception as exc:
        print(f"DATABASE EXPORT ERROR uid={uid}: {exc}", flush=True)
        tg("sendMessage", {"chat_id": chat_id, "text": "The export failed. Check the logs or try again later."})
        return False


def _alarm_owner(uid):
    return BOT_WIDE_OWNER_ID if is_admin(uid) else int(uid)


def _alarm_queue_sync(alarm):
    if not supabase or not isinstance(alarm,dict):
        return False
    alarm_id=str(alarm.get("alarm_id") or "")
    if not alarm_id:
        return False
    tasks=supabase.db[_scheduled_task_queue.COLLECTION]
    tasks.delete_many({"task_type":"alarm_reminder","payload.alarm_id":alarm_id,"status":"queued"})
    if not alarm.get("enabled") or not alarm.get("next_fire_at"):
        if not alarm.get("enabled"):
            deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
            pending=list(deliveries.find({"alarm_id":alarm_id,"pending":True}))
            grouped={}
            keys=[]
            for row in pending:
                chat=int(row.get("chat_id") or row.get("recipient_id") or 0)
                mid=int(row.get("message_id") or 0)
                if chat and mid:
                    grouped.setdefault(chat,[]).append(mid)
                if row.get("delivery_key"):
                    keys.append(str(row["delivery_key"]))
            for chat, message_ids in grouped.items():
                for offset in range(0,len(message_ids),100):
                    tg("deleteMessages",{"chat_id":chat,"message_ids":message_ids[offset:offset+100]})
            if keys:
                deliveries.update_many(
                    {"delivery_key":{"$in":keys},"pending":True},
                    {"$set":{"pending":False,"acknowledged_at":datetime.now(timezone.utc)}},
                )
                tasks.delete_many({"task_type":"alarm_repeat","payload.delivery_key":{"$in":keys},"status":"queued"})
        return True
    due=alarm.get("next_fire_at")
    # Mongo may contain legacy ISO timestamps as strings; normalize safely.
    if isinstance(due, str):
        try:
            due=datetime.fromisoformat(due.replace("Z","+00:00"))
        except ValueError:
            print(f"ALARM SCHEDULE SKIP: alarm_id={alarm_id} invalid next_fire_at={due!r}",flush=True)
            return False
    if not isinstance(due, datetime):
        print(f"ALARM SCHEDULE SKIP: alarm_id={alarm_id} unsupported next_fire_at type={type(due).__name__}",flush=True)
        return False
    if due.tzinfo is None:
        due=due.replace(tzinfo=timezone.utc)
    due=due.astimezone(timezone.utc)
    key="alarm_"+alarm_id+"_"+str(int(due.timestamp()))
    payload={"admin_id":int(alarm.get("created_by") or 0),
             "chat_id":int(alarm.get("notify_chat_id") or alarm.get("created_by") or 0),
             "alarm_id":alarm_id}
    _scheduled_task_queue.enqueue(supabase.db,key,"alarm_reminder",payload,available_at=due)
    SCHEDULED_TASK_WAKE.set()
    return True


def _alarm_api_uid(body):
    # Permanently disable the removed alarm/reminder feature.
    return None


def _alarm_public_doc(item):
    return _alarm_clock.public_alarm(item)


def _ack_alarm_reminders(uid, chat_id):
    if not supabase or not uid or int(chat_id or 0) != int(uid):
        return 0
    try:
        deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
        pending=list(deliveries.find({"recipient_id":int(uid),"pending":True}).limit(100))
        if not pending:
            return 0
        message_ids=[int(row.get("message_id") or 0) for row in pending if int(row.get("message_id") or 0)]
        for offset in range(0,len(message_ids),100):
            tg("deleteMessages",{"chat_id":int(chat_id),"message_ids":message_ids[offset:offset+100]})
        keys=[str(row.get("delivery_key") or "") for row in pending if row.get("delivery_key")]
        deliveries.update_many(
            {"delivery_key":{"$in":keys},"pending":True},
            {"$set":{"pending":False,"acknowledged_at":datetime.now(timezone.utc)}},
        )
        if keys:
            supabase.db[_scheduled_task_queue.COLLECTION].delete_many(
                {"task_type":"alarm_repeat","payload.delivery_key":{"$in":keys},"status":"queued"}
            )
        return len(pending)
    except Exception as exc:
        print(f"ALARM ACK ERROR uid={uid}: {exc}",flush=True)
        return 0


def _alarm_widget_content(uid):
    base = str(WEBHOOK_URL or "").rstrip("/")
    rows = []
    lines = ["REMINDERS", "━━━━━━━━━━━━━━━━━━"]
    if not supabase:
        lines.extend(["", "Reminder storage is temporarily unavailable."])
    else:
        try:
            collection = supabase.db[_alarm_clock.COLLECTION]
            # One read returns the active reminders; derive both count and
            # upcoming preview locally instead of issuing a second count query.
            active = list(collection.find({
                "owner_id": _alarm_owner(uid), "enabled": True,
            }).sort("next_fire_at", 1))
            total = len(active)
            upcoming = [item for item in active if item.get("next_fire_at")][:4]
            lines.extend(["", f"Active reminders: {total}", ""])
            if not upcoming:
                lines.append("No upcoming reminders. Add a reminder to get started.")
            for item in upcoming:
                public = _alarm_public_doc(item)
                due = item.get("next_fire_at")
                try:
                    due_text = due.astimezone(_alarm_clock._zone(public["timezone"])).strftime("%a, %d %b · %I:%M %p")
                except Exception:
                    due_text = "Time set"
                kind = "ANIME RELEASE" if public.get("kind") == "anime" else "REMINDER"
                title = html_lib.escape(public.get("title") or "Reminder")
                lines.append(f"<b>{kind} · {title}</b>")
                if public.get("kind") == "anime":
                    details = " · ".join(x for x in (public.get("episode"), public.get("platform")) if x)
                    if details:
                        lines.append(html_lib.escape(details))
                lines.append(html_lib.escape(due_text))
                lines.append("")
                if base and public.get("alarm_id"):
                    rows.append([btn("EDIT · " + (public.get("title") or "Reminder")[:18], web_app=base + "/alarm-clock?alarm_id=" + public["alarm_id"])])
        except Exception as exc:
            print(f"ALARM CHAT WIDGET ERROR uid={uid}: {exc}", flush=True)
            lines.extend(["", "Could not load reminders right now. Please refresh."])
    if base.startswith("https://"):
        rows.insert(0, [
            btn("OPEN ALARM WIDGET", web_app=base + "/alarm-clock"),
            btn("ADD REMINDER", web_app=base + "/alarm-clock?new=anime"),
        ])
    rows.append([btn("REFRESH", "alarm_widget"), btn("BACK", "root")])
    return "\n".join(lines), rows


def alarm_widget(uid, chat_id, mid=None):
    if not is_admin(uid):
        return False
    text, rows = _alarm_widget_content(uid)
    if mid:
        return edit(chat_id, mid, text, rows, uid=uid)
    return command_panel_send(uid, chat_id, text, rows)


@app.get("/alarm-clock")
def alarm_clock_page():
    page=Path(__file__).parent / "features" / "alarm_clock.html"
    if not page.is_file():
        return "Alarm Clock is not installed",404
    response=send_file(str(page),mimetype="text/html",max_age=0)
    response.headers["Cache-Control"]="no-store, no-cache, must-revalidate"
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="no-referrer"
    response.headers["Permissions-Policy"]="camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"]="default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; style-src 'self' 'unsafe-inline'; connect-src 'self'; media-src 'self' https://*.animethemes.moe; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'"
    return response


@app.post("/api/alarms/list")
def alarm_api_list():
    body=request.get_json(silent=True) or {}
    uid=_alarm_api_uid(body)
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    if not supabase:
        return jsonify(ok=False,error="Alarm storage is unavailable."),503
    try:
        _alarm_clock.ensure_indexes(supabase.db)
        items=list(supabase.db[_alarm_clock.COLLECTION].find({"owner_id":_alarm_owner(uid)}).sort([("enabled",-1),("next_fire_at",1)]).limit(200))
        return jsonify(ok=True,alarms=[_alarm_public_doc(item) for item in items],timezone=str(body.get("timezone") or "Asia/Kolkata"))
    except Exception as exc:
        print(f"ALARM LIST ERROR uid={uid}: {exc}",flush=True)
        return jsonify(ok=False,error="Could not load reminders."),500


@app.post("/api/alarms/save")
def alarm_api_save():
    body=request.get_json(silent=True) or {}
    uid=_alarm_api_uid(body)
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    if not supabase:
        return jsonify(ok=False,error="Alarm storage is unavailable."),503
    try:
        _alarm_clock.ensure_indexes(supabase.db)
        alarm=_alarm_clock.save_alarm(supabase.db,uid,body.get("alarm") or {})
        _alarm_queue_sync(alarm)
        return jsonify(ok=True,alarm=_alarm_public_doc(alarm))
    except ValueError as exc:
        return jsonify(ok=False,error=str(exc)),400
    except Exception as exc:
        print(f"ALARM SAVE ERROR uid={uid}: {exc}",flush=True)
        return jsonify(ok=False,error="Could not save this reminder."),500


@app.post("/api/alarms/toggle")
def alarm_api_toggle():
    body=request.get_json(silent=True) or {}
    uid=_alarm_api_uid(body)
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    if not supabase:
        return jsonify(ok=False,error="Alarm storage is unavailable."),503
    try:
        alarm=_alarm_clock.toggle_alarm(supabase.db,uid,str(body.get("alarm_id") or ""),bool(body.get("enabled")))
        if not alarm:
            return jsonify(ok=False,error="Reminder not found."),404
        _alarm_queue_sync(alarm)
        return jsonify(ok=True,alarm=_alarm_public_doc(alarm))
    except ValueError as exc:
        return jsonify(ok=False,error=str(exc)),400
    except Exception as exc:
        print(f"ALARM TOGGLE ERROR uid={uid}: {exc}",flush=True)
        return jsonify(ok=False,error="Could not update this reminder."),500


@app.post("/api/alarms/delay")
def alarm_api_delay():
    body = request.get_json(silent=True) or {}
    uid = _alarm_api_uid(body)
    if not uid:
        return jsonify(ok=False, error="Telegram session invalid or access denied."), 401
    if not supabase:
        return jsonify(ok=False, error="Alarm storage is unavailable."), 503
    try:
        alarm = _alarm_clock.delay_alarm(
            supabase.db, uid, str(body.get("alarm_id") or ""), body.get("delay_minutes")
        )
        if not alarm:
            return jsonify(ok=False, error="Reminder not found."), 404
        _alarm_queue_sync(alarm)
        return jsonify(ok=True, alarm=_alarm_public_doc(alarm))
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:
        print(f"ALARM DELAY ERROR uid={uid}: {exc}", flush=True)
        return jsonify(ok=False, error="Could not delay this reminder."), 500


@app.post("/api/alarms/delete")
def alarm_api_delete():
    body=request.get_json(silent=True) or {}
    uid=_alarm_api_uid(body)
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    if not supabase:
        return jsonify(ok=False,error="Alarm storage is unavailable."),503
    alarm_id=str(body.get("alarm_id") or "")
    try:
        deleted=_alarm_clock.delete_alarm(supabase.db,uid,alarm_id)
        tasks=supabase.db[_scheduled_task_queue.COLLECTION]
        tasks.delete_many({"task_type":"alarm_reminder","payload.alarm_id":alarm_id,"status":"queued"})
        deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
        for pending in deliveries.find({"alarm_id":alarm_id,"pending":True}):
            mid=int(pending.get("message_id") or 0)
            if mid:
                tg("deleteMessage",{"chat_id":int(pending.get("chat_id") or pending.get("recipient_id") or 0),"message_id":mid})
            delivery_key=str(pending.get("delivery_key") or "")
            deliveries.update_one({"delivery_key":delivery_key,"pending":True},{"$set":{"pending":False,"acknowledged_at":datetime.now(timezone.utc)}})
            if delivery_key:
                tasks.delete_many({"task_type":"alarm_repeat","payload.delivery_key":delivery_key,"status":"queued"})
        return jsonify(ok=True,deleted=bool(deleted))
    except Exception as exc:
        print(f"ALARM DELETE ERROR uid={uid}: {exc}",flush=True)
        return jsonify(ok=False,error="Could not delete this reminder."),500


@app.get("/post-editor")
def post_editor_page():
    editor_path=Path(__file__).parent / "features" / "rich_editor.html"
    if not editor_path.is_file():
        return "Rich editor is not installed",404
    response=send_file(str(editor_path),mimetype="text/html",max_age=0)
    response.headers["Cache-Control"]="no-store, no-cache, must-revalidate"
    response.headers["X-Content-Type-Options"]="nosniff"
    return response


@app.post("/api/post-editor/load")
def post_editor_load():
    body=request.get_json(silent=True) or {}
    uid=_post_editor_auth(body.get("init_data"))
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied. Open the editor from inside the bot."),401
    pid=str(body.get("draft_id") or "")[:80]
    d=draft_load(pid,uid) if pid else None
    if not d or int(d.get("created_by") or 0)!=uid:
        return jsonify(ok=False,error="Post draft was not found or access is denied."),404
    if _media_items_get(d) or bool((d.get("edit_target") or {}).get("has_media")):
        return jsonify(ok=False,error="Remove the separate Media attachment before using the Visual Rich Editor."),409
    media_preview={str(item.get("id")):_post_editor_media_preview_url(uid,pid,str(item.get("id"))) for item in (d.get("rich_media") or []) if isinstance(item,dict) and item.get("id")}
    return jsonify(ok=True,embed_url=d.get("embed_url") or "",embed_style=d.get("embed_style","inside"),embed_position=d.get("embed_position","bottom"),name=str(d.get("name") or "Post"),title=str(d.get("title") or ""),title_html=str(d.get("rich_title_title_html") or ""),html=str(d.get("rich_title_content") or ""),is_rtl=bool(d.get("rich_is_rtl")),media_preview=media_preview)


def _post_editor_media_preview_url(uid, pid, media_id):
    expires=int(time.time())+21600
    payload=f"{int(uid)}|{str(pid)}|{str(media_id)}|{expires}"
    encoded=base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    signature=hmac.new(BOT_TOKEN.encode("utf-8"),encoded.encode("ascii"),hashlib.sha256).hexdigest()
    base=str(WEBHOOK_URL or "").rstrip("/")
    return f"{base}/api/post-editor/media-preview?token={encoded}.{signature}"


@app.get("/api/post-editor/media-preview")
def post_editor_media_preview():
    token=str(request.args.get("token") or "")
    try:
        encoded,signature=token.split(".",1)
        expected=hmac.new(BOT_TOKEN.encode("utf-8"),encoded.encode("ascii"),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,signature):
            return "Invalid preview token",403
        padded=encoded+"="*((4-len(encoded)%4)%4)
        uid_text,pid,media_id,expires=base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8").split("|",3)
        uid=int(uid_text)
        if uid not in ADMIN_IDS or int(expires)<int(time.time()):
            return "Preview token expired",403
        d=draft_load(pid,uid)
        if not d or int(d.get("created_by") or 0)!=uid:
            return "Post draft unavailable",404
        item=next((x for x in (d.get("rich_media") or []) if isinstance(x,dict) and str(x.get("id") or "")==media_id),None)
        if not item:
            return "Media unavailable",404
        file_id=str(item.get("file_id") or "")
        if not file_id:
            return "Media unavailable",404
        info=telegram_limits.get(_tg_session(), f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",params={"file_id":file_id},timeout=(10,20)).json()
        if not info.get("ok"):
            return "Telegram media lookup failed",502
        file_path=str((info.get("result") or {}).get("file_path") or "")
        if not file_path or ".." in file_path:
            return "Telegram media path invalid",502
        upstream=telegram_limits.get(_tg_session(), f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}",stream=True,timeout=(10,90))
        if not upstream.ok:
            upstream.close()
            return "Telegram media download failed",502
        def stream_media():
            try:
                for chunk in upstream.iter_content(64*1024):
                    if chunk:yield chunk
            finally:
                upstream.close()
        response=Response(stream_with_context(stream_media()),mimetype=str(item.get("mime_type") or "application/octet-stream"))
        response.headers["Cache-Control"]="private, max-age=300"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["Content-Disposition"]="inline"
        return response
    except Exception as exc:
        print(f"RICH MEDIA PREVIEW ERROR: {type(exc).__name__}",flush=True)
        return "Unable to load media preview",400


@app.post("/api/post-editor/upload")
def post_editor_upload():
    if request.content_length and request.content_length>21*1024*1024:
        return jsonify(ok=False,error="The upload request exceeds the 20 MB limit."),413
    uid=_post_editor_auth(request.form.get("init_data"))
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    pid=str(request.form.get("draft_id") or "")[:80]
    d=draft_load(pid,uid) if pid else None
    if not d or int(d.get("created_by") or 0)!=uid:
        return jsonify(ok=False,error="Post draft was not found or access is denied."),404
    if _media_items_get(d) or bool((d.get("edit_target") or {}).get("has_media")):
        return jsonify(ok=False,error="Remove the separate Media attachment and reopen the Rich Editor."),409
    upload=request.files.get("file")
    if not upload:
        return jsonify(ok=False,error="No upload file was provided."),400
    raw=upload.read(20*1024*1024+1)
    if not raw or len(raw)>20*1024*1024:
        return jsonify(ok=False,error="The file is empty or exceeds the 20 MB limit."),413
    filename=str(upload.filename or "rich-media")[:180]
    mime=str(upload.mimetype or "application/octet-stream").lower()
    if mime=="image/gif":
        method,field,media_type,tag="sendAnimation","animation","animation","video"
    elif mime in {"image/jpeg","image/png"}:
        method,field,media_type,tag="sendPhoto","photo","photo","img"
    elif mime=="video/mp4":
        method,field,media_type,tag="sendVideo","video","video","video"
    elif mime in {"audio/mpeg","audio/mp4"}:
        method,field,media_type,tag="sendAudio","audio","audio","audio"
    else:
        method,field,media_type,tag="sendDocument","document","document","tg-document"
    if not BOT_TOKEN:
        return jsonify(ok=False,error="BOT_TOKEN is missing."),503
    if mime in {"image/jpeg","image/png"} and len(raw)>10*1024*1024:
        method,field,media_type,tag="sendDocument","document","document","tg-document"
    try:
        response=telegram_limits.post(_tg_session(),
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            data={"chat_id":str(uid)},
            files={field:(filename,raw,mime)},
            timeout=(10,90),
        )
        result=response.json()
    except Exception as exc:
        print(f"RICH MEDIA UPLOAD ERROR uid={uid}: {type(exc).__name__}",flush=True)
        return jsonify(ok=False,error="Telegram upload failed. Check the network connection and file format."),502
    if not result.get("ok"):
        description=str(result.get("description") or "Telegram rejected this file")[:300]
        return jsonify(ok=False,error=description),400
    message=result.get("result") or {}
    media_obj=message.get(field)
    if method=="sendPhoto":
        photos=message.get("photo") or []
        media_obj=max(photos,key=lambda x:int(x.get("file_size") or 0),default={})
    file_id=str((media_obj or {}).get("file_id") or "")
    message_id=int(message.get("message_id") or 0)
    if not file_id:
        if message_id:tg("deleteMessage",{"chat_id":uid,"message_id":message_id})
        return jsonify(ok=False,error="Telegram did not return a file_id."),502
    if message_id:
        tg("deleteMessage",{"chat_id":uid,"message_id":message_id})
    media_id="rmi_"+uuid.uuid4().hex[:16]
    rich_media=list(d.get("rich_media") or [])
    rich_media.append({"id":media_id,"type":media_type,"file_id":file_id,"file_name":filename,"mime_type":mime})
    # Saved HTML may still reference early uploads. Prune by actual IDs at save time.
    d["rich_media"]=rich_media
    d["updated_at"]=time.time()
    if not draft_save(d):
        return jsonify(ok=False,error="The uploaded file could not be saved. Check draft storage."),503
    scheme="video" if media_type=="animation" else ("photo" if media_type=="photo" else ("audio" if media_type=="audio" else ("video" if media_type=="video" else "document")))
    return jsonify(ok=True,id=media_id,tag=tag,src=f"tg://{scheme}?id={media_id}",preview_url=_post_editor_media_preview_url(uid,pid,media_id),file_name=filename)


@app.post("/api/post-editor/save")
def post_editor_save():
    body=request.get_json(silent=True) or {}
    uid=_post_editor_auth(body.get("init_data"))
    if not uid:
        return jsonify(ok=False,error="Telegram session invalid or access denied."),401
    pid=str(body.get("draft_id") or "")[:80]
    d=draft_load(pid,uid) if pid else None
    if not d or int(d.get("created_by") or 0)!=uid:
        return jsonify(ok=False,error="Post draft was not found or access is denied."),404
    if _media_items_get(d) or bool((d.get("edit_target") or {}).get("has_media")):
        return jsonify(ok=False,error="Remove the separate Media attachment and reopen the Rich Editor."),409
    if "embed_url" in body:
        url = str(body.get("embed_url") or "").strip()
        if url and not _embed_block(url):
            return jsonify(ok=False,error="Invalid embed URL."),400
        d.update(embed_url=url, embed_style="link" if body.get("embed_style")=="link" else "inside",
                 embed_position="top" if body.get("embed_position")=="top" else "bottom")
    rich_html=str(body.get("html") or "")
    title_text=str(body.get("title") or "")[:256]
    title_html=str(body.get("title_html") or "")[:4096]
    title_markup=title_html or (_html_escape(title_text) if title_text else "")
    if not rich_html.strip() and not title_markup and not d.get("embed_url"):
        return jsonify(ok=False,error="Post content is empty."),400
    if len(("<h1>"+title_markup+"</h1>"+rich_html if title_markup else rich_html).encode("utf-8"))>32768:
        return jsonify(ok=False,error="Rich content exceeds the 32,768-byte limit."),400
    old_tokens=[match.group(0) for match in _post_count_pattern().finditer(_post_count_template(d))]
    new_token_template="\n".join((title_text,title_html,rich_html))
    new_tokens=[match.group(0) for match in _post_count_pattern().finditer(new_token_template)]
    if old_tokens!=new_tokens:d["title_count"]=0
    # The Mini App emits Telegram's supported Rich HTML tags only. Keep the
    # content as HTML so Telegram, not the browser, performs final rendering.
    d["rich_title_format"]="html"
    d["rich_title_content"]=rich_html
    d["rich_title_title_html"]=title_html
    used_media_ids=set(re.findall(r"tg://(?:photo|video|document|audio)\?id=([A-Za-z0-9_-]{1,64})",rich_html))
    d["rich_media"]=[item for item in (d.get("rich_media") or []) if isinstance(item,dict) and str(item.get("id") or "") in used_media_ids]
    d["title"]=title_text
    d["title_entities"]=[]
    d["rich_is_rtl"]=bool(body.get("is_rtl"))
    d["updated_at"]=time.time()
    if not draft_save(d):
        return jsonify(ok=False,error="The draft could not be saved. Check the database connection."),503
    # Refresh the existing Builder panel and preview in place; no new navigation
    # history or panel is created by the Web Editor.
    try:
        if d.get("edit_target"):
            active=_active_panel_for_chat(uid)
            if active and int(active[0])==int(uid) and int(active[1] or 0):
                builder(int(uid),int(active[1]),d)
        else:
            refs=_draft_panel_refs_load(uid,pid)
            panel=refs.get("builder") if isinstance(refs,dict) else None
            if isinstance(panel,dict) and panel.get("chat_id") and panel.get("message_id"):
                builder(int(panel["chat_id"]),int(panel["message_id"]),d)
    except Exception as exc:
        print(f"POST EDITOR PANEL REFRESH ERROR: {exc}",flush=True)
    return jsonify(ok=True,saved=True)


@app.get("/")
def health_root():
    return _health_response()


@app.get("/health")
def health():
    return _health_response()


# Aiogram 3 owns Telegram update parsing and transport. Existing business
# handlers remain behind a compatibility boundary to preserve behavior safely.
import asyncio
from aiogram import Bot as AiogramBot, Dispatcher as AiogramDispatcher, Router as AiogramRouter
from aiogram.types import Update as AiogramUpdate, BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault

_AIROGRAM_BOT = None
_AIROGRAM_DISPATCHER = None
_AIROGRAM_LOOP = None
_AIROGRAM_LOOP_THREAD = None
_AIROGRAM_START_LOCK = threading.RLock()
_AIROGRAM_POLLING_TASK = None


# Aiogram 3 owns Telegram update parsing and transport. Existing business
# handlers remain behind a compatibility boundary to preserve behavior safely.
import asyncio
from aiogram import Bot as AiogramBot, Dispatcher as AiogramDispatcher, Router as AiogramRouter
from aiogram.types import Update as AiogramUpdate, Message as AiogramMessage, CallbackQuery as AiogramCallbackQuery, BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault

_AIROGRAM_BOT = None
_AIROGRAM_DISPATCHER = None
_AIROGRAM_LOOP = None
_AIROGRAM_LOOP_THREAD = None
_AIROGRAM_START_LOCK = threading.RLock()
_AIROGRAM_POLLING_TASK = None


# Telegram chat-action status is shown under the bot name in the chat header.
# Every configured owner is parsed once from OWNER_ID near the main config.
OWNER_ID = min(OWNER_IDS) if OWNER_IDS else 0


def _owner_chat_action_for_update(data):
    """Show native status only while an explicit long-running task is executing."""
    payload = (
        (data or {}).get("callback_query")
        or (data or {}).get("message")
        or (data or {}).get("channel_post")
        or (data or {}).get("edited_channel_post")
        or {}
    )
    # Ordinary messages, menu navigation, and routine callbacks must never
    # display an Action Status. Only the task workflows below may show it.
    task_commands = {"change", "copy_messages", "extract"}
    message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
    text = str(message.get("text") or message.get("caption") or "").strip()
    command = re.match(r"^/([a-z0-9_]+)(?:@[a-z0-9_]+)?(?:\s|$)", text, re.IGNORECASE)
    if command and command.group(1).lower() in task_commands:
        return "typing"

    callback_data = str(payload.get("data") or "").strip().lower()
    if callback_data:
        callback_action = re.match(r"^(change|copy|extract)(?:[:_]|$)", callback_data)
        if callback_action:
            return "typing"
    return None


def _owner_chat_action_for_method(method, payload=None):
    """Return a supported native action only for an actual outbound media send."""
    actions = {
        "sendPhoto": "upload_photo",
        "sendVideo": "upload_video",
        "sendAnimation": "upload_video",
        "sendVoice": "upload_voice",
        "sendDocument": "upload_document",
        "sendVideoNote": "upload_video_note",
    }
    action = actions.get(str(method or ""))
    if action or method != "sendMediaGroup":
        return action
    media_types = {
        str(item.get("type") or "")
        for item in (payload or {}).get("media", [])
        if isinstance(item, dict) and item.get("type")
    }
    if len(media_types) != 1:
        return None
    return {
        "photo": "upload_photo",
        "video": "upload_video",
        "document": "upload_document",
    }.get(next(iter(media_types)))


def _owner_processing_set_action(action):
    """Keep the task label stable; Telegram chat actions cannot accept custom text."""
    state = getattr(TG_LOCAL, "owner_action_state", None)
    if not state:
        return
    with state["lock"]:
        state["action"] = "Proccesing"


def _owner_processing_begin(uid, update_data=None):
    uid = int(uid or 0)
    # OWNER_ID is retained as a compatibility fallback for tests/legacy callers
    # that override the old single-owner constant at runtime.
    owner_ids = OWNER_IDS or ({OWNER_ID} if OWNER_ID else set())
    if uid not in owner_ids:
        return None
    initial_action = _owner_chat_action_for_update(update_data or {})
    if not initial_action:
        return None
    # Keep the lightweight Telegram chat-action indicator, but never send a
    # separate "Processing" message for every incoming command or update.
    state = {"action": "Proccesing", "lock": threading.RLock()}
    return {"chat_id": uid, "status_message_id": None, "state": state}


def _owner_processing_end(handle):
    if not handle:
        return
    chat_id = int(handle.get("chat_id") or OWNER_ID or 0)
    message_id = handle.get("status_message_id")
    if message_id and chat_id:
        try:
            tg("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception as exc:
            print(f"OWNER PROCESSING STATUS DELETE ERROR chat_id={chat_id}: {exc}", flush=True)


def _current_process_is_valid():
    uid = getattr(TG_LOCAL, "process_uid", None)
    generation = getattr(TG_LOCAL, "process_generation", None)
    return uid is None or generation is None or _process_generation(uid) == int(generation)


if _change_feature:
    try:
        _change_feature.set_process_cancel_checker(_current_process_is_valid)
        _change_feature.set_chat_action_setter(_owner_processing_set_action)
    except Exception as _change_action_error:
        print(f"CHANGE CHAT ACTION SETUP ERROR: {_change_action_error}", flush=True)


def _process_update(data):
    payload = data.get("callback_query") or data.get("message") or data.get("channel_post") or data.get("edited_channel_post") or {}
    # Resolve the actor before reading generation/cancel-fence metadata. This
    # function runs in the background worker, not in the webhook's local scope.
    actor = payload.get("from") or {}
    chat = payload.get("chat") or (payload.get("message") or {}).get("chat") or {}
    uid = int(actor.get("id") or chat.get("id") or 0)
    if not uid:
        raise ValueError("Cannot process Telegram update without an actor/chat ID")
    generation = int(data.get("_process_generation", _process_generation(uid)))
    message_id = int(data.get("_process_message_id") or 0)
    cancel_fence = int(data["_process_cancel_fence"] if "_process_cancel_fence" in data else _process_cancel_fence(uid))
    indicator = _owner_processing_begin(uid, data)
    previous_action_state = getattr(TG_LOCAL, "owner_action_state", None)
    previous_process_uid = getattr(TG_LOCAL, "process_uid", None)
    previous_process_generation = getattr(TG_LOCAL, "process_generation", None)
    if indicator:
        TG_LOCAL.owner_action_state = indicator["state"]
    TG_LOCAL.process_uid = uid
    TG_LOCAL.process_generation = generation
    try:
        if message_id and message_id < cancel_fence:
            print(f"PROCESS SKIPPED: durable cancel fence uid={uid} message_id={message_id} fence={cancel_fence}", flush=True)
            return
        if _process_generation(uid) != generation:
            print(f"PROCESS SKIPPED: stale queued update uid={uid} generation={generation}", flush=True)
            return
        with _update_user_lock(uid):
            if _process_generation(uid) != generation:
                raise _ProcessCancelled()
            if data.get("callback_query"):
                callback(data["callback_query"])
            elif data.get("message") or data.get("channel_post") or data.get("edited_channel_post"):
                process_message(data.get("message") or data.get("channel_post") or data.get("edited_channel_post"))
    except _ProcessCancelled:
        print(f"PROCESS CANCELLED: uid={uid} generation={generation} reason=new_command", flush=True)
    except BaseException as exc:
        if type(exc).__name__ in {"_ChangeProcessCancelled"}:
            print(f"PROCESS CANCELLED: uid={uid} generation={generation} reason=new_command", flush=True)
        elif isinstance(exc, Exception):
            print(f"UPDATE ERROR: {exc}", flush=True)
            traceback.print_exc()
        else:
            raise
    finally:
        TG_LOCAL.process_uid = previous_process_uid
        TG_LOCAL.process_generation = previous_process_generation
        if indicator:
            _owner_processing_end(indicator)
        TG_LOCAL.owner_action_state = previous_action_state


async def _dispatch_aiogram_event(kind, event, bot=None):
    """Queue updates off-loop, but never silently discard one when a bounded
    worker queue is full. In polling mode the handler must finish before Aiogram
    acknowledges the update, so use an awaited thread fallback on saturation."""
    try:
        payload = event.model_dump(mode="python", by_alias=True, exclude_none=True)
        update = await asyncio.to_thread(_prepare_queued_update, {kind: payload})
        uid = int((payload.get("from") or {}).get("id") or 0)
        if uid:
            await _register_user_command_scope(uid, allowed=is_admin(uid))
        if kind == "callback_query":
            callback_id = payload.get("id")
            if callback_id:
                try:
                    ack_future = ACK_BACKGROUND.submit(answer, callback_id)
                    if ack_future.done() and ack_future.exception() is not None:
                        await asyncio.to_thread(answer, callback_id)
                except Exception as exc:
                    print(f"CALLBACK ACK QUEUE ERROR: {exc}", flush=True)
                    await asyncio.to_thread(answer, callback_id)
            future = CALLBACK_BACKGROUND.submit(_process_update, update)
        else:
            future = UPDATE_BACKGROUND.submit(_process_update, update)
        if future.done() and future.exception() is not None:
            print(f"AIOGRAM QUEUE SATURATED: processing {kind} uid={uid} inline fallback thread", flush=True)
            await asyncio.to_thread(_process_update, update)
        else:
            print(f"AIOGRAM QUEUED: kind={kind} uid={uid}", flush=True)
    except Exception as exc:
        print(f"AIOGRAM DISPATCH ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        raise

async def _aiogram_message_handler(message: AiogramMessage):
    await _dispatch_aiogram_event("message", message)


async def _aiogram_channel_post_handler(message: AiogramMessage):
    await _dispatch_aiogram_event("channel_post", message)


async def _aiogram_edited_channel_post_handler(message: AiogramMessage):
    await _dispatch_aiogram_event("edited_channel_post", message)


async def _aiogram_callback_handler(callback_query: AiogramCallbackQuery, bot: AiogramBot):
    await _dispatch_aiogram_event("callback_query", callback_query, bot)


BOT_COMMANDS = [
    # Canonical command names; handlers and feature modules use these same names.
    ("settings", "Open the Bot settings"),
    ("change", "Change captions and video covers"),
    ("anime", "Repeated posts and updated links"),
    ("auto", "Process and publish episodes automatically"),
    ("auto_settings", "Manage automatic publishing settings"),
    ("allpromo", "Broadcast to selected destinations"),
    ("ongoing", "Publish a post with a changing button link"),
    ("post", "Create multiple types of posts"),
    ("edit", "Edit Messages in place"),
    ("copy_messages", "Copy messages to selected chats"),
    ("fake_buttons", "Add Fake Quality Buttons"),
    ("caption", "Generate and send three caption formats"),
    ("extract", "Messages with selected skips"),
    ("font_changer", "Font Changer"),
    ("replace_links", "Replace usernames in links"),
    ("replace_media", "Replace media on forwarded channel posts"),
    ("details", "Get Telegram I'D of Users, Bots And Chats"),
    ("export", "Export drafts and reminders as JSON"),
    ("add_admin", "Promote selected users in a channel or group"),
    ("done", "Finish the current selection"),
    ("cancel", "Cancel the active process"),
    ("start", "Open the main menu"),
    ("commands", "Open the main menu"),
    ("stop", "Stop the active process"),
    ("reset", "Reset the current process"),
    ("set_ongoing", "Configure ongoing destinations and button"),
]


OWNER_COMMANDS = frozenset("/" + name for name, _ in BOT_COMMANDS)
_COMMAND_SCOPE_USERS = {}

async def _register_user_command_scope(uid, allowed=True):
    uid = int(uid or 0)
    allowed = bool(allowed and is_admin(uid))
    if not uid or _AIROGRAM_BOT is None or _COMMAND_SCOPE_USERS.get(uid) == bool(allowed):
        return
    try:
        if allowed:
            commands = [BotCommand(command=command, description=_fontpost_small_caps(description)) for command, description in BOT_COMMANDS]
        else:
            commands = [BotCommand(command="start", description="Hᴇʟʟᴏ Wᴏʀʟᴅ ✨")]
        await _AIROGRAM_BOT.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=uid))
        _COMMAND_SCOPE_USERS[uid] = bool(allowed)
        print(f"BOT COMMAND MENU: {'authorized' if allowed else 'restricted'} scope registered uid={uid}", flush=True)
    except Exception as exc:
        print(f"BOT COMMAND MENU USER SCOPE ERROR uid={uid}: {exc}", flush=True)

async def _register_bot_commands():
    try:
        # Default menu is intentionally restricted; authorized users receive a
        # chat-specific command scope when they interact with the bot.
        await _AIROGRAM_BOT.delete_my_commands(scope=BotCommandScopeAllPrivateChats())
        await _AIROGRAM_BOT.set_my_commands(
            [BotCommand(command="start", description="Hᴇʟʟᴏ Wᴏʀʟᴅ ✨")],
            scope=BotCommandScopeDefault(),
        )
        for uid in sorted(OWNER_IDS):
            await _register_user_command_scope(uid)
        print("BOT COMMAND MENU: default /start-only and authorized scopes registered", flush=True)
    except Exception as exc:
        print(f"BOT COMMAND MENU REGISTRATION ERROR: {exc}", flush=True)


async def _widget_query_handler(event):
    query = event.model_dump(mode="json", by_alias=True, exclude_none=True)
    await asyncio.to_thread(widget.answer, query, tg, is_admin)


def _ensure_aiogram_transport():
    global _AIROGRAM_BOT, _AIROGRAM_DISPATCHER, _AIROGRAM_LOOP, _AIROGRAM_LOOP_THREAD
    with _AIROGRAM_START_LOCK:
        if _AIROGRAM_BOT is not None and _AIROGRAM_LOOP is not None and _AIROGRAM_LOOP.is_running():
            return True
        if not BOT_TOKEN:
            print("AIOGRAM: BOT_TOKEN missing; update receiver not started", flush=True)
            return False
        _AIROGRAM_BOT = AiogramBot(token=BOT_TOKEN)
        _AIROGRAM_BOT.session.middleware(telegram_limits.aiogram_request)
        _AIROGRAM_DISPATCHER = AiogramDispatcher()
        router = AiogramRouter(name="legacy-business-handler-bridge")
        for kind in ("widget_query", "shared_widget_query"):
            observer = getattr(router, kind, None)
            if observer is not None:
                observer.register(_widget_query_handler)
        router.message.register(_aiogram_message_handler)
        router.channel_post.register(_aiogram_channel_post_handler)
        router.edited_channel_post.register(_aiogram_edited_channel_post_handler)
        router.callback_query.register(_aiogram_callback_handler)
        _AIROGRAM_DISPATCHER.include_router(router)
        _AIROGRAM_LOOP = asyncio.new_event_loop()

        def _run_loop():
            asyncio.set_event_loop(_AIROGRAM_LOOP)
            _AIROGRAM_LOOP.run_forever()

        _AIROGRAM_LOOP_THREAD = threading.Thread(target=_run_loop, daemon=True, name="aiogram-v3-event-loop")
        _AIROGRAM_LOOP_THREAD.start()
        asyncio.run_coroutine_threadsafe(_register_bot_commands(), _AIROGRAM_LOOP)
        print("AIOGRAM: v3 dispatcher initialized", flush=True)
        return True


@app.post("/webhook")
def webhook():
    if REQUIRE_WEBHOOK_SECRET:
        if not WEBHOOK_SECRET_TOKEN:
            return "Webhook secret is not configured", 503
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET_TOKEN):
            return "Forbidden", 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return "Invalid Telegram update", 400
    if not _ensure_aiogram_transport():
        return "Telegram bot is not configured", 503

    query = data.get("widget_query") or data.get("shared_widget_query")
    if isinstance(query, dict):
        widget.answer(query, tg, is_admin)
        return "OK", 200

    # Aiogram validates Telegram's update schema. Do not synchronously wait for
    # Dispatcher.feed_update() here: production logs show that call timing out
    # before any handler starts, causing Telegram to retry updates forever.
    try:
        update = AiogramUpdate.model_validate(data, context={"bot": _AIROGRAM_BOT})
        if update.callback_query:
            kind = "callback_query"
            payload = update.callback_query.model_dump(mode="python", by_alias=True, exclude_none=True)
        elif update.message:
            kind = "message"
            payload = update.message.model_dump(mode="python", by_alias=True, exclude_none=True)
        elif update.channel_post:
            kind = "channel_post"
            payload = update.channel_post.model_dump(mode="python", by_alias=True, exclude_none=True)
        elif update.edited_channel_post:
            kind = "edited_channel_post"
            payload = update.edited_channel_post.model_dump(mode="python", by_alias=True, exclude_none=True)
        else:
            print(f"AIOGRAM IGNORED UPDATE: update_id={data.get('update_id')}", flush=True)
            return "OK", 200

        legacy_update = _prepare_queued_update({kind: payload})
        uid = int((payload.get("from") or {}).get("id") or 0)
        if uid and _AIROGRAM_LOOP and _COMMAND_SCOPE_USERS.get(uid) != is_admin(uid):
            asyncio.run_coroutine_threadsafe(_register_user_command_scope(uid), _AIROGRAM_LOOP)
        # Ephemeral replies have a 15-second eligibility window. Process these
        # callback buttons directly instead of waiting behind the callback queue.
        if kind=="callback_query" and str(payload.get("data") or "").startswith("ep:"):
            _handle_ephemeral_button_callback(payload)
            print(f"EPHEMERAL CALLBACK PROCESSED uid={uid} update_id={data.get('update_id')}",flush=True)
            return "OK",200
        # BoundedThreadPoolExecutor signals saturation through a failed Future,
        # not by raising from submit(). Check acceptance before acknowledging the
        # webhook, otherwise Telegram updates can be silently dropped under load.
        if kind == "callback_query":
            future = CALLBACK_BACKGROUND.submit(_process_update, legacy_update)
        else:
            future = UPDATE_BACKGROUND.submit(_process_update, legacy_update)
        if future.done() and future.exception() is not None:
            raise RuntimeError(f"{kind} update was not accepted by background queue: {future.exception()}")
        if kind == "callback_query":
            callback_id = payload.get("id")
            if callback_id:
                try:
                    ack_future = ACK_BACKGROUND.submit(answer, callback_id)
                    if ack_future.done() and ack_future.exception() is not None:
                        print(f"CALLBACK ACK QUEUE FULL: {ack_future.exception()}; using fallback thread", flush=True)
                        threading.Thread(
                            target=answer, args=(callback_id,),
                            daemon=True, name="callback-ack-fallback",
                        ).start()
                except Exception as exc:
                    print(f"CALLBACK ACK QUEUE ERROR: {exc}", flush=True)
                    threading.Thread(
                        target=answer, args=(callback_id,),
                        daemon=True, name="callback-ack-fallback",
                    ).start()
        print(f"AIOGRAM VALIDATED AND QUEUED: kind={kind} uid={uid} update_id={data.get('update_id')}", flush=True)
        return "OK", 200
    except Exception as exc:
        print(f"AIOGRAM WEBHOOK ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
        return "Update processing failed", 500


def _process_scheduled_tasks_once(max_tasks=100):
    """Process only tasks that are due after an explicit wake-up."""
    if not supabase:
        print("SCHEDULED TASK PROCESSOR: storage unavailable; worker is idle", flush=True)
        return
    worker_id = "event-%s" % uuid.uuid4().hex[:8]
    print(f"SCHEDULED TASK PROCESSOR: event run id={worker_id} types=delete_messages", flush=True)

    processed = 0
    failed = 0
    for _ in range(max(1, min(500, int(max_tasks)))):
        task = None
        try:
            task = _scheduled_task_queue.claim(
                supabase.db, worker_id,
                supported_types=("delete_messages",),
            )
            if not task:
                break
            key = task.get("task_key")
            token = task.get("claim_token")
            payload = task.get("payload") or {}
            if not token:
                raise RuntimeError("scheduled task claim missing fencing token")
            if task.get("task_type") == "delete_messages":
                chat_id = int(payload.get("chat_id") or 0)
                message_ids = [int(mid) for mid in (payload.get("message_ids") or []) if int(mid or 0)]
                if not chat_id or not message_ids:
                    raise ValueError("delete_messages requires chat_id and message_ids")
                for offset in range(0, len(message_ids), 100):
                    result = tg("deleteMessages", {"chat_id": chat_id, "message_ids": message_ids[offset:offset + 100]})
                    if not result.get("ok"):
                        description = str(result.get("description") or result)
                        # Deletion is idempotent for our purpose; Telegram may report
                        # that a message is already gone, which is a successful outcome.
                        if not any(term in description.lower() for term in ("message to delete not found", "message_id_invalid", "message identifier is not specified")):
                            raise RuntimeError(description)
                _scheduled_task_queue.complete(supabase.db, key, token)
                print(f"SHARED TASK DONE type=delete_messages key={key} worker={worker_id}", flush=True)
            elif task.get("task_type") == "alarm_reminder":
                alarm_id = str(payload.get("alarm_id") or "")
                alarm = supabase.db[_alarm_clock.COLLECTION].find_one({
                    "alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID
                })
                now = datetime.now(timezone.utc)
                due = alarm.get("next_fire_at") if isinstance(alarm, dict) else None
                if not alarm or not alarm.get("enabled") or not due:
                    _scheduled_task_queue.complete(supabase.db, key, token, {"skipped": True})
                    continue
                if isinstance(due, str):
                    due = datetime.fromisoformat(due.replace('Z', '+00:00'))
                if not isinstance(due, datetime):
                    raise TypeError('alarm next_fire_at must be datetime or ISO string')
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                due = due.astimezone(timezone.utc)
                if due > now + timedelta(seconds=3):
                    _scheduled_task_queue.complete(supabase.db, key, token, {"stale": True})
                    _alarm_queue_sync(alarm)
                    continue

                # Never deliver release reminders that missed their window by more than 5 minutes.
                # Restart/retry catch-up should advance the schedule, not spam stale releases.
                lateness = (now - due).total_seconds()
                if lateness > 300:
                    advanced = _alarm_clock.advance_after_fire(alarm, now)
                    updates = {"enabled": bool(advanced.get("enabled")), "next_fire_at": advanced.get("next_fire_at"),
                               "updated_at": now, "completed_at": advanced.get("completed_at"), "delayed": False,
                               "last_skipped_at": now, "last_skipped_due_at": due}
                    if "episode_number" in advanced:
                        updates["episode_number"] = advanced["episode_number"]
                        updates["episode"] = advanced["episode"]
                    supabase.db[_alarm_clock.COLLECTION].update_one(
                        {"alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID, "next_fire_at": due}, {"$set": updates})
                    _scheduled_task_queue.complete(supabase.db, key, token, {"skipped": "overdue", "lateness_seconds": int(lateness)})
                    if advanced.get("enabled") and advanced.get("next_fire_at"):
                        refreshed = supabase.db[_alarm_clock.COLLECTION].find_one({"alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID})
                        _alarm_queue_sync(refreshed)
                    print(f"ALARM SKIPPED OVERDUE id={alarm_id} lateness_seconds={int(lateness)}", flush=True)
                    continue

                title = str(alarm.get("title") or "Reminder")[:80]
                note = str(alarm.get("note") or "")[:500]
                if str(alarm.get("kind") or "general") == "anime":
                    anime_name = str(alarm.get("anime_title") or title)[:120]
                    season_label = str(alarm.get("season_label") or "").strip()[:80]
                    episode = str(alarm.get("episode") or "")[:40]
                    platform = str(alarm.get("platform") or "")[:80]
                    local_due = due.astimezone(ZoneInfo(str(alarm.get("timezone") or "Asia/Kolkata")))
                    release_text = local_due.strftime("%d %b %Y · %I:%M %p") + " Kolkata (IST)"
                    body = "ANIME RELEASE REMINDER\n" + anime_name
                    if season_label:
                        body += "\n" + season_label
                    if episode:
                        body += " · " + episode
                    body += "\nRelease: " + release_text
                    if platform:
                        body += "\nPlatform: " + platform
                    if note:
                        body += "\n\n" + note
                else:
                    body = "REMINDER\n" + title + (("\n\n" + note) if note else "")

                markup = None

                # One shared reminder record is delivered to every configured owner.
                # Receipts let failed jobs retry only owners who have not received it.
                recipients = sorted(OWNER_IDS) or [int(alarm.get("created_by") or 0)]
                _alarm_clock.ensure_indexes(supabase.db)
                deliveries = supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
                due_key = str(int(due.timestamp()))
                delivery_failures = []
                for recipient_id in recipients:
                    if not recipient_id:
                        continue
                    delivery_key = alarm_id + ":" + due_key + ":" + str(recipient_id)
                    previous=deliveries.find_one({"delivery_key":delivery_key})
                    if previous and (previous.get("pending") or previous.get("acknowledged_at")):
                        continue
                    # Never send another copy while the previous occurrence is
                    # still waiting for the user. A new alert is allowed only
                    # after Uploaded/Dismiss is pressed, or after a snooze timer
                    # has elapsed and delivered its single replacement message.
                    outstanding=deliveries.find_one({
                        "alarm_id":alarm_id,
                        "recipient_id":int(recipient_id),
                        "$or":[
                            {"pending":True},
                            {"snoozed_until":{"$gt":now}},
                            {"snooze_delivery_started_at":{"$exists":True}},
                        ],
                    })
                    if outstanding:
                        print(
                            f"ALARM DELIVERY SUPPRESSED id={alarm_id} recipient={recipient_id} "
                            f"reason=previous_alert_not_acknowledged",
                            flush=True,
                        )
                        continue
                    callback_token=hashlib.sha1(delivery_key.encode("utf-8")).hexdigest()[:24]
                    markup={"inline_keyboard":[[
                        {"text":"Snooze 30 min","callback_data":"alarm_snooze:"+callback_token},
                        {"text":"Uploaded","callback_data":"alarm_uploaded:"+callback_token},
                    ]]}
                    result = tg("sendMessage", {
                        "chat_id": int(recipient_id), "text": body, "reply_markup": markup
                    })
                    if not result.get("ok"):
                        delivery_failures.append(
                            str(recipient_id) + ": " +
                            str(result.get("description") or "Telegram rejected the message")
                        )
                        continue
                    deliveries.update_one(
                        {"delivery_key": delivery_key},
                        {"$set": {
                            "alarm_id": alarm_id, "due_at": due, "owner_id": int(recipient_id), "recipient_id":int(recipient_id),
                            "chat_id":int(recipient_id),"message_id":int((result.get("result") or {}).get("message_id") or 0),
                            "callback_token":callback_token,"pending":True,"body":body,
                            "created_at": datetime.now(timezone.utc),
                        }},
                        upsert=True,
                    )
                if delivery_failures:
                    raise RuntimeError("Reminder delivery retry needed: " + "; ".join(delivery_failures))

                advanced = _alarm_clock.advance_after_fire(alarm, now)
                updates = {
                    "enabled": bool(advanced.get("enabled")),
                    "next_fire_at": advanced.get("next_fire_at"),
                    "last_fired_at": now, "updated_at": now,
                    "completed_at": advanced.get("completed_at"), "delayed": False,
                }
                if "episode_number" in advanced:
                    updates["episode_number"] = advanced["episode_number"]
                    updates["episode"] = advanced["episode"]
                supabase.db[_alarm_clock.COLLECTION].update_one(
                    {"alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID, "next_fire_at": due},
                    {"$set": updates},
                )
                _scheduled_task_queue.complete(supabase.db, key, token, {"delivered_to": recipients})
                if advanced.get("enabled") and advanced.get("next_fire_at"):
                    refreshed = supabase.db[_alarm_clock.COLLECTION].find_one({
                        "alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID
                    })
                    _alarm_queue_sync(refreshed)
                print(f"ALARM DELIVERED id={alarm_id} owners={len(recipients)}", flush=True)
            elif task.get("task_type") == "alarm_snooze":
                delivery_key=str(payload.get("delivery_key") or "")
                deliveries=supabase.db[_alarm_clock.DELIVERIES_COLLECTION]
                now=datetime.now(timezone.utc)
                record=deliveries.find_one({
                    "delivery_key":delivery_key,
                    "pending":False,
                    "snoozed_until":{"$lte":now},
                })
                if not record:
                    _scheduled_task_queue.complete(supabase.db,key,token,{"cancelled":True})
                    continue
                chat_id=int(record.get("chat_id") or payload.get("chat_id") or 0)
                callback_token=str(record.get("callback_token") or hashlib.sha1(delivery_key.encode("utf-8")).hexdigest()[:24])
                body=str(record.get("body") or "REMINDER")
                markup={"inline_keyboard":[[
                    {"text":"Snooze 30 min","callback_data":"alarm_snooze:"+callback_token},
                    {"text":"Uploaded","callback_data":"alarm_uploaded:"+callback_token},
                ]]}
                # Claim the elapsed snooze before sending. This prevents a
                # retried worker from delivering the same snooze twice.
                claim_snooze=deliveries.update_one(
                    {
                        "delivery_key":delivery_key,
                        "pending":False,
                        "snoozed_until":{"$lte":now},
                        "snooze_delivery_started_at":{"$exists":False},
                    },
                    {"$set":{"snooze_delivery_started_at":now}},
                )
                if getattr(claim_snooze,"modified_count",0)!=1:
                    _scheduled_task_queue.complete(supabase.db,key,token,{"already_claimed":True})
                    continue
                result=tg("sendMessage",{"chat_id":chat_id,"text":body,"reply_markup":markup})
                if not result.get("ok"):
                    deliveries.update_one(
                        {
                            "delivery_key":delivery_key,
                            "pending":False,
                            "snoozed_until":{"$lte":now},
                            "snooze_delivery_started_at":{"$exists":True},
                        },
                        {"$unset":{"snooze_delivery_started_at":""}},
                    )
                    raise RuntimeError(str(result.get("description") or "Snoozed reminder delivery failed"))
                new_mid=int((result.get("result") or {}).get("message_id") or 0)
                saved=deliveries.update_one(
                    {"delivery_key":delivery_key,"pending":False,"snoozed_until":{"$lte":now}},
                    {"$set":{"message_id":new_mid,"pending":True,"last_snoozed_at":now},
                     "$unset":{"snoozed_until":"","snooze_delivery_started_at":""}},
                )
                if getattr(saved,"modified_count",0)!=1:
                    if new_mid:
                        tg("deleteMessage",{"chat_id":chat_id,"message_id":new_mid})
                    _scheduled_task_queue.complete(supabase.db,key,token,{"cancelled_during_send":True})
                    continue
                _scheduled_task_queue.complete(supabase.db,key,token,{"message_id":new_mid})
                print(f"ALARM SNOOZE DELIVERED key={delivery_key} chat={chat_id}",flush=True)
            else:
                raise ValueError("unsupported scheduled task type")
            processed += 1
        except Exception as exc:
            failed += 1
            print(f"SCHEDULED TASK ERROR: {type(exc).__name__}: {exc}", flush=True)
            if task:
                try:
                    _scheduled_task_queue.retry(
                        supabase.db, task.get("task_key"), task.get("claim_token"),
                        exc, task.get("attempts", 1),
                    )
                except Exception as retry_exc:
                    print(f"SCHEDULED TASK RETRY PERSISTENCE ERROR: {retry_exc}", flush=True)
    return {"processed": processed, "failed": failed, "worker_id": worker_id}


def _scheduled_task_worker():
    """Wait for the next due task; wake immediately whenever a task is queued."""
    supported_types=("delete_messages",)
    while not SCHEDULED_TASK_WORKER_STOP.is_set():
        SCHEDULED_TASK_WAKE.clear()
        try:
            if not supabase:
                SCHEDULED_TASK_WAKE.wait()
                continue
            _process_scheduled_tasks_once(max_tasks=100)
            due=_scheduled_task_queue.next_wakeup_at(supabase.db,supported_types)
            timeout=None
            if due:
                if due.tzinfo is None:
                    due=due.replace(tzinfo=timezone.utc)
                timeout=max(0.0,(due-datetime.now(timezone.utc)).total_seconds())
            # None means no queued work: sleep indefinitely until a real enqueue.
            SCHEDULED_TASK_WAKE.wait(timeout)
        except Exception as exc:
            print(f"SCHEDULED TASK WORKER ERROR: {type(exc).__name__}: {exc}; waiting for next explicit wake",flush=True)
            # No timer-based retry/check loop. New scheduled work or a user
            # action wakes the runner; due-task retries have their own due time. 
            SCHEDULED_TASK_WAKE.wait()


def _start_scheduled_task_worker():
    global SCHEDULED_TASK_WORKER_THREAD
    with SCHEDULED_TASK_WORKER_LOCK:
        if SCHEDULED_TASK_WORKER_THREAD and SCHEDULED_TASK_WORKER_THREAD.is_alive():
            return
        SCHEDULED_TASK_WORKER_STOP.clear()
        SCHEDULED_TASK_WAKE.set()
        SCHEDULED_TASK_WORKER_THREAD=threading.Thread(
            target=_scheduled_task_worker,daemon=True,name="post-scheduled-task-runner"
        )
        SCHEDULED_TASK_WORKER_THREAD.start()
        print("SCHEDULED TASK WORKER: event-driven runner started",flush=True)



def _initialize_alarm_schedule():
    # Alarm/reminder scheduling is retired. Keep the generic worker for transient message cleanup only.
    if supabase:
        try:
            _scheduled_task_queue.ensure_indexes(supabase.db)
            print("SCHEDULE INIT: transient cleanup only", flush=True)
        except Exception as exc:
            print(f"SCHEDULE INIT ERROR: {type(exc).__name__}: {exc}", flush=True)




def _initialize_background_services():
    # MongoDB schedule/index seeding can be slow or temporarily blocked.
    # Never let that delay webhook registration or stop Telegram replies.
    try:
        _initialize_alarm_schedule()
    except Exception as exc:
        print(f"BACKGROUND SCHEDULE INIT ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
    try:
        _start_scheduled_task_worker()
    except Exception as exc:
        print(f"BACKGROUND TASK WORKER START ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
    try:
        if _anime_feature and hasattr(_anime_feature, "recover_queued_tasks"):
            _feature_panel_call(_anime_feature, "recover_queued_tasks", tg, is_admin, ADMIN_IDS)
    except Exception as exc:
        print(f"ANIME QUEUE RECOVERY ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
    try:
        if _change_feature and hasattr(_change_feature, "recover_queued_tasks"):
            _feature_panel_call(_change_feature, "recover_queued_tasks", tg, is_admin, ADMIN_IDS)
    except Exception as exc:
        print(f"CHANGE QUEUE RECOVERY ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()
    try:
        if _forward_feature and hasattr(_forward_feature, "recover_pending"):
            _feature_panel_call(_forward_feature, "recover_pending", tg, is_admin, ADMIN_IDS, _command_panel_ids_load)
    except Exception as exc:
        print(f"COPY QUEUE RECOVERY ERROR: {type(exc).__name__}", flush=True)
    try:
        if _auto_feature and hasattr(_auto_feature, "recover_pending"):
            _feature_panel_call(_auto_feature, "recover_pending", tg, is_admin, ADMIN_IDS)
    except Exception as exc:
        print(f"AUTO QUEUE RECOVERY ERROR: {type(exc).__name__}: {exc}", flush=True)
        traceback.print_exc()


def start_update_receiver():
    global _AIROGRAM_POLLING_TASK
    if not _ensure_aiogram_transport():
        return
    with _AIROGRAM_START_LOCK:
        if getattr(start_update_receiver, "_started", False):
            return
        start_update_receiver._started = True

    # Start non-critical database scheduling only after the Telegram receiver
    # is initialized; it must not block webhook registration or bot responses.
    threading.Thread(
        target=_initialize_background_services,
        daemon=True,
        name="post-background-initialization",
    ).start()

    if WEBHOOK_URL:
        result = register_webhook()
        if result.get("ok"):
            print("UPDATE TRANSPORT: Aiogram v3 webhook", flush=True)
            return
        print("UPDATE TRANSPORT: webhook registration failed; falling back to Aiogram polling", flush=True)
    try:
        tg("deleteWebhook", {"drop_pending_updates": False})
    except Exception as exc:
        print(f"AIOGRAM POLLING: deleteWebhook exception: {exc}", flush=True)

    async def _start_polling():
        try:
            await _AIROGRAM_DISPATCHER.start_polling(
                _AIROGRAM_BOT,
                allowed_updates=["message", "channel_post", "edited_channel_post", "callback_query", "widget_query", "shared_widget_query"],
                handle_signals=False,
            )
        except Exception as exc:
            print(f"AIOGRAM POLLING ERROR: {exc}", flush=True)
            traceback.print_exc()

    _AIROGRAM_POLLING_TASK = asyncio.run_coroutine_threadsafe(_start_polling(), _AIROGRAM_LOOP)
    print("UPDATE TRANSPORT: Aiogram v3 polling", flush=True)


def register_default_admin_rights():
    """Ask for every Telegram admin right when this bot is added to chats."""
    common = {
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_delete_messages": True,
        "can_manage_video_chats": True,
        "can_restrict_members": True,
        "can_promote_members": True,
        "can_change_info": True,
        "can_invite_users": True,
        "can_post_stories": True,
        "can_edit_stories": True,
        "can_delete_stories": True,
        "can_send_welcome_messages": True,
    }
    group_rights = {**common, "can_pin_messages": True, "can_manage_topics": True, "can_manage_tags": True}
    channel_rights = {**common, "can_post_messages": True, "can_edit_messages": True, "can_manage_direct_messages": True}
    for label, rights, for_channels in (("groups", group_rights, False), ("channels", channel_rights, True)):
        result = tg("setMyDefaultAdministratorRights", {"rights": rights, "for_channels": for_channels})
        print("DEFAULT ADMIN RIGHTS: target=%s ok=%s error=%s" % (label, bool(result.get("ok")), str(result.get("description") or "")[:250]), flush=True)

def register_webhook():
    if not BOT_TOKEN or not WEBHOOK_URL:
        return {"ok": False, "description": "BOT_TOKEN or WEBHOOK_URL missing"}
    if REQUIRE_WEBHOOK_SECRET and not WEBHOOK_SECRET_TOKEN:
        return {"ok": False, "description": "WEBHOOK_SECRET_TOKEN missing"}
    register_default_admin_rights()
    url=WEBHOOK_URL if WEBHOOK_URL.endswith("/webhook") else WEBHOOK_URL+"/webhook"
    payload={"url":url,"allowed_updates":["message","channel_post","edited_channel_post","callback_query"],"drop_pending_updates":False,"max_connections":5}
    if WEBHOOK_SECRET_TOKEN:
        payload["secret_token"]=WEBHOOK_SECRET_TOKEN
    result=tg("setWebhook",payload)
    print(f"WEBHOOK REGISTER: ok={bool(result.get('ok'))} url={url!r}",flush=True)
    if result.get("ok"):
        info=tg("getWebhookInfo",{})
        details=info.get("result") or {}
        actual_url=str(details.get("url") or "").rstrip("/")
        expected_url=url.rstrip("/")
        last_error=str(details.get("last_error_message") or "")
        print(
            "WEBHOOK VERIFY: ok=%s bot_id=%s url_match=%s max_connections=%s pending=%s ip=%s last_error_date=%s last_error=%s"
            % (
                bool(info.get("ok")), BOT_ID, actual_url==expected_url,
                details.get("max_connections","default"), details.get("pending_update_count",0), details.get("ip_address",""),
                details.get("last_error_date",""), last_error[:300],
            ),
            flush=True,
        )
    else:
        print("WEBHOOK VERIFY: skipped because setWebhook failed",flush=True)
    return result


if __name__ == "__main__":
    start_update_receiver()
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT","5000")))
else:
    start_update_receiver()
