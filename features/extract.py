"""Forward configured batches from a Telegram source range to a selected destination.

Uses Telegram forwardMessage (never copyMessage), preserving the forwarded tag.
Missing/deleted IDs and non-forwardable service notifications do not consume skips.
"""
import re
import os
import threading
import time

_LOCK = threading.RLock()
_STATES = {}
_WORKERS = {}

FIXED_DESTINATION_ID = int(os.getenv("EXTRACT_DESTINATION_ID") or 0)
_MISSING_TERMS = (
    "message to forward not found",
    "message_id_invalid",
    "message identifier is not specified",
    "message to forward not found",
    "message can't be forwarded",
    "message cannot be forwarded",
)

def _prompt(tg, uid, text):
    result = tg("sendMessage", {
        "chat_id": int(uid),
        "text": "<i>" + __import__("html").escape(str(text or "")) + "</i>",
        "parse_mode": "HTML",
    })
    if not result.get("ok"):
        print(f"EXTRACT PROMPT ERROR uid={uid}: {result}", flush=True)
    else:
        message_id = int((result.get("result") or {}).get("message_id") or 0)
        with _LOCK:
            state = _STATES.get(int(uid))
            if state is not None and message_id:
                state.setdefault("bot_messages", []).append(message_id)
    return result

def _delete(tg, chat_id, message_id):
    if not chat_id or not message_id:
        return
    try:
        tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})
    except Exception as exc:
        print(f"EXTRACT DELETE ERROR chat={chat_id} message={message_id}: {exc}", flush=True)

def _parse_link(value):
    text = str(value or "").strip()
    match = re.search(
        r"(?:https?://)?(?:www\.)?t\.me/(?:c/(\d+)/(\d+)|([A-Za-z][A-Za-z0-9_]{3,})/(\d+))(?:\?[^\s]*)?",
        text, re.I,
    )
    if not match:
        return None
    if match.group(1):
        return {"chat_id": int("-100" + match.group(1)), "message_id": int(match.group(2))}
    return {"chat_id": "@" + match.group(3), "message_id": int(match.group(4))}

def _resolve_link(msg, tg):
    parsed = _parse_link(msg.get("text") or msg.get("caption") or "")
    if parsed:
        chat_id = parsed["chat_id"]
        if isinstance(chat_id, str):
            info = tg("getChat", {"chat_id": chat_id})
            if not info.get("ok"):
                return None, None, str(info.get("description") or "Could not resolve the public channel.")
            chat_id = int((info.get("result") or {}).get("id") or 0)
        return (int(chat_id), int(parsed["message_id"]), "") if chat_id else (None, None, "Invalid source chat.")
    origin = msg.get("forward_origin") or {}
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat_id = (origin.get("chat") or {}).get("id")
        message_id = origin.get("message_id")
        if chat_id and message_id:
            return int(chat_id), int(message_id), ""
    old_chat = msg.get("forward_from_chat") or {}
    if old_chat.get("id") and msg.get("forward_from_message_id"):
        return int(old_chat["id"]), int(msg["forward_from_message_id"]), ""
    return None, None, "Send a valid Telegram post link or forward the original source message."


def _source_admin_check(tg, chat_id):
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not me.get("ok") or not bot_id:
        return False, "Could not verify the bot account."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this source chat.")
    status = str((member.get("result") or {}).get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in the source channel/group."
    return True, ""

def _destination_admin_check(tg, chat_id):
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not me.get("ok") or not bot_id:
        return False, "Could not verify the bot account."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this destination.")
    data = member.get("result") or {}
    status = str(data.get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in the selected destination."
    if status != "creator" and data.get("can_post_messages") is False:
        return False, "Bot needs permission to post messages in the selected destination."
    return True, ""


def _is_missing_error(result):
    description = str((result or {}).get("description") or "").lower()
    return any(term in description for term in _MISSING_TERMS)

def _run_extract(tg, uid, state, source_chat_id, first_id, last_id, skip_count, process_count, destination_id=None):
    destinations = list(dict.fromkeys(
        int(value) for value in (state.get("destination_ids") or ([destination_id] if destination_id else [uid]))
        if int(value or 0)
    ))
    sent_total = skipped_total = missing_total = failed_total = 0
    skip_count = int(skip_count)
    process_count = int(process_count)
    total_ids = max(0, last_id - first_id + 1)
    progress_mid = int(state.get("progress_message_id") or 0)
    names = {str(item.get("id")): str(item.get("title") or "Destination") for item in state.get("destinations") or []}
    reports = []
    try:
        for destination_id in destinations:
            if state["cancel_event"].is_set():
                break
            sent = skipped = missing = failed = 0
            skip_remaining = 0
            process_remaining = process_count
            for message_id in range(first_id, last_id + 1):
                if state["cancel_event"].is_set():
                    break
                is_skip_phase = skip_remaining > 0
                result = tg("forwardMessage", {
                    "chat_id": int(uid if is_skip_phase else destination_id),
                    "from_chat_id": int(source_chat_id),
                    "message_id": int(message_id),
                    "disable_notification": bool(is_skip_phase),
                })
                if not result.get("ok"):
                    if _is_missing_error(result):
                        missing += 1
                        continue
                    failed += 1
                    print(f"EXTRACT FORWARD FAILED uid={uid} source={source_chat_id}:{message_id} destination={destination_id}: {result}", flush=True)
                    break
                forwarded_mid = int((result.get("result") or {}).get("message_id") or 0)
                if is_skip_phase:
                    if not forwarded_mid or not tg("deleteMessage", {"chat_id": int(uid), "message_id": forwarded_mid}).get("ok"):
                        failed += 1
                        break
                    skipped += 1
                    skip_remaining -= 1
                    if skip_remaining == 0:
                        process_remaining = process_count
                else:
                    sent += 1
                    process_remaining -= 1
                    if process_remaining == 0:
                        skip_remaining = skip_count
                        if skip_remaining == 0:
                            process_remaining = process_count
                if (sent + skipped + missing) % 25 == 0:
                    _prompt(tg, uid, "Processing {}: {} forwarded · {} skipped · {} unavailable".format(
                        names.get(str(destination_id), str(destination_id)), sent, skipped, missing
                    ))
                if message_id < last_id and not state["cancel_event"].is_set():
                    time.sleep(0.04)
            sent_total += sent
            skipped_total += skipped
            missing_total += missing
            failed_total += failed
            reports.append("{}: forwarded {}, skipped {}, unavailable {}, errors {}".format(
                names.get(str(destination_id), str(destination_id)), sent, skipped, missing, failed
            ))
    except BaseException as exc:
        if isinstance(exc, Exception):
            failed_total += 1
            print(f"EXTRACT WORKER ERROR uid={uid}: {type(exc).__name__}: {exc}", flush=True)
        else:
            raise
    finally:
        cancelled = state["cancel_event"].is_set()
        with _LOCK:
            if _STATES.get(int(uid)) is state:
                _STATES.pop(int(uid), None)
            _WORKERS.pop(int(uid), None)
        summary = (
            "Extraction cancelled." if cancelled else "Extraction complete."
        ) + "\nForwarded: {}\nSkipped: {}\nUnavailable/deleted: {}\nErrors: {}\nRange IDs: {}".format(
            sent_total, skipped_total, missing_total, failed_total, total_ids
        )
        if reports:
            summary += "\n\n" + "\n".join(reports)
        _prompt(tg, uid, ("✨ " if not cancelled and not failed_total else "") + summary)
        if progress_mid:
            _delete(tg, uid, progress_mid)


def has_active_state(uid):
    with _LOCK:
        return int(uid) in _STATES

def cleanup_transients(tg, uid, preserve_state=False):
    uid = int(uid)
    with _LOCK:
        state = _STATES.get(uid)
        if state and not preserve_state:
            state["cancel_event"].set()
            _STATES.pop(uid, None)
            message_ids = list(state.get("bot_messages") or [])
        else:
            message_ids = []
    for message_id in message_ids:
        _delete(tg, uid, message_id)
    return True

def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    if str(chat.get("type") or "") != "private" or uid not in set(admin_ids or []) or not is_admin(uid):
        return False
    with _LOCK:
        state = _STATES.get(uid)
    if command in {"/cancel", "/stop"} and state:
        state["cancel_event"].set()
        with _LOCK:
            _STATES.pop(uid, None)
        for message_id in list(state.get("bot_messages") or []):
            _delete(tg, uid, message_id)
        tg("sendMessage", {"chat_id": uid, "text": "Extraction cancelled.", "reply_markup": {"remove_keyboard": True}})
        return True
    if command == "/extract":
        if state:
            state["cancel_event"].set()
            for message_id in list(state.get("bot_messages") or []):
                _delete(tg, uid, message_id)
        ok, error = _destination_admin_check(tg, FIXED_DESTINATION_ID)
        if not ok:
            with _LOCK:
                _STATES.pop(uid, None)
            _delete(tg, cid, int(msg.get("message_id") or 0))
            _prompt(tg, uid, "Configured extraction destination is unavailable: " + error)
            return True
        state = {
            "step": "skip", "cancel_event": threading.Event(),
            "progress_message_id": 0, "bot_messages": [],
            "destination_id": FIXED_DESTINATION_ID,
            "destination_ids": [FIXED_DESTINATION_ID],
            "destinations": [{"id": FIXED_DESTINATION_ID, "title": "Configured destination"}],
        }
        with _LOCK:
            _STATES[uid] = state
        _delete(tg, cid, int(msg.get("message_id") or 0))
        _prompt(tg, uid, "Configured destination is set. How many existing messages should be SKIPPED in each cycle? Send 0 for no skips. Use /cancel to stop.")
        return True
    if not state:
        return False
    if command:
        if command in {"/done"}:
            state["cancel_event"].set()
            with _LOCK:
                _STATES.pop(uid, None)
            for message_id in list(state.get("bot_messages") or []):
                _delete(tg, uid, message_id)
            tg("sendMessage", {"chat_id": uid, "text": "Extraction cancelled.", "reply_markup": {"remove_keyboard": True}})
            return True
        return False
    mid = int(msg.get("message_id") or 0)
    if state.get("step") == "skip":
        try:
            count = int(text)
            if count < 0 or count > 100000:
                raise ValueError()
        except (TypeError, ValueError):
            _delete(tg, cid, mid)
            _prompt(tg, uid, "Please send a whole number from 0 to 100000.")
            return True
        state["skip_count"] = count
        state["step"] = "process_count"
        _delete(tg, cid, mid)
        _prompt(tg, uid, "How many messages should be FORWARDED to the selected destination after each skip batch? Send a number greater than 0.")
        return True
    if state.get("step") == "process_count":
        try:
            count = int(text)
            if count < 1 or count > 100000:
                raise ValueError()
        except (TypeError, ValueError):
            _delete(tg, cid, mid)
            _prompt(tg, uid, "Please send a whole number from 1 to 100000.")
            return True
        state["process_count"] = count
        state["step"] = "first"
        _delete(tg, cid, mid)
        _prompt(tg, uid, "Now send the FIRST message link from the source channel/group.")
        return True
    if state.get("step") in {"first", "last"}:
        source_chat_id, source_message_id, error = _resolve_link(msg, tg)
        if source_chat_id is None:
            _delete(tg, cid, mid)
            _prompt(tg, uid, error)
            return True
        if state.get("step") == "first":
            ok, error = _source_admin_check(tg, source_chat_id)
            if not ok:
                _delete(tg, cid, mid)
                _prompt(tg, uid, error)
                return True
            state["source_chat_id"] = source_chat_id
            state["first_id"] = source_message_id
            state["step"] = "last"
            _delete(tg, cid, mid)
            _prompt(tg, uid, "First message saved. Now send the LAST message link from the same source.")
            return True
        if source_chat_id != int(state.get("source_chat_id") or 0):
            _delete(tg, cid, mid)
            _prompt(tg, uid, "Last message must belong to the same source chat.")
            return True
        first_id = int(state.get("first_id") or 0)
        if source_message_id < first_id:
            _delete(tg, cid, mid)
            _prompt(tg, uid, "Last message ID must be greater than or equal to the first message ID.")
            return True
        state["step"] = "processing"
        state["cancel_event"] = threading.Event()
        _delete(tg, cid, mid)
        processing = _prompt(tg, uid, f"Starting extraction: IDs {first_id}–{source_message_id}.")
        state["progress_message_id"] = int((processing.get("result") or {}).get("message_id") or 0)
        worker = threading.Thread(
            target=_run_extract,
            args=(tg, uid, state, int(source_chat_id), first_id, int(source_message_id), int(state["skip_count"]), int(state["process_count"]), list(state.get("destination_ids") or [state.get("destination_id") or uid])),
            daemon=True,
            name=f"extract-{uid}",
        )
        with _LOCK:
            _WORKERS[uid] = worker
        worker.start()
        return True
    return True
