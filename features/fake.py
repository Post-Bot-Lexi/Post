"""One-shot /fake_buttons workflow that edits the original forwarded channel posts."""
import os
import threading
import time
import uuid

_LOCK = threading.RLock()
_STATES = {}

LINK = os.getenv("QUALITY_BUTTON_URL", "")
BUTTONS = [
    [{"text": "480p [SD]", "url": LINK, "style": "danger", "_preserve_button_content": True},
     {"text": "720p [HD]", "url": LINK, "style": "danger", "_preserve_button_content": True}],
    [{"text": "1080p [FHD]", "url": LINK, "style": "danger", "_preserve_button_content": True}],
] if LINK else []


def _delete(tg, chat_id, message_id):
    if not message_id:
        return
    try:
        tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})
    except Exception as exc:
        print(f"FAKE DELETE ERROR chat={chat_id} message={message_id}: {exc}", flush=True)


def _source_post(msg):
    """Return the original channel chat/message IDs from Telegram forward metadata."""
    origin = msg.get("forward_origin") or {}
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        message_id = origin.get("message_id")
    else:
        chat = msg.get("forward_from_chat") or {}
        chat_id = chat.get("id")
        message_id = msg.get("forward_from_message_id")
    try:
        chat_id = int(chat_id)
        message_id = int(message_id)
    except (TypeError, ValueError):
        return None
    if not chat_id or not message_id or str(chat.get("type") or "channel") != "channel":
        return None
    return {"chat_id": chat_id, "message_id": message_id}


def _confirmation(tg, uid, state):
    with _LOCK:
        current = _STATES.get(uid)
        if current is not state or state.get("cancelled") or not state.get("messages"):
            return
        old_mid = int(state.get("panel_mid") or 0)
        count = len(state["messages"])
        token = state["token"]
    panel_text = f"FAKE POST\n\n{count} forwarded message(s) ready. Press Done to add the buttons to the original channel posts."
    keyboard = {"inline_keyboard": [[
        {"text": "Done", "callback_data": "fake:done:" + token, "style": "success"},
        {"text": "Cancel", "callback_data": "fake:cancel:" + token, "style": "danger"},
    ]]}
    result = tg("sendMessage", {
        "chat_id": int(uid), "text": panel_text, "reply_markup": keyboard,
        "disable_web_page_preview": True,
    })
    if not result.get("ok"):
        print(f"FAKE CONFIRMATION ERROR uid={uid}: {result}", flush=True)
        return
    mid = int((result.get("result") or {}).get("message_id") or 0)
    with _LOCK:
        if _STATES.get(uid) is state and not state.get("cancelled"):
            previous_mid = int(state.get("panel_mid") or 0)
            state["panel_mid"] = mid
        else:
            previous_mid = 0
            if mid:
                _delete(tg, uid, mid)
    if previous_mid and previous_mid != mid:
        _delete(tg, uid, previous_mid)


def _schedule_confirmation(tg, uid, state):
    old_timer = state.get("timer")
    if old_timer:
        old_timer.cancel()
    timer = threading.Timer(1.0, _confirmation, args=(tg, uid, state))
    timer.daemon = True
    state["timer"] = timer
    timer.start()


def _cancel_state(tg, uid, state):
    timer = state.get("timer")
    if timer:
        timer.cancel()
    state["cancelled"] = True
    _delete(tg, uid, state.get("panel_mid"))
    with _LOCK:
        if _STATES.get(uid) is state:
            _STATES.pop(uid, None)


def has_active_state(uid):
    with _LOCK:
        return int(uid) in _STATES


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    private_admin = (str(chat.get("type") or "") == "private"
                     and uid in admin_ids and is_admin(uid))
    if not private_admin:
        return False

    with _LOCK:
        state = _STATES.get(uid)

    if command == "/fake_buttons":
        if state:
            _cancel_state(tg, uid, state)
        state = {"token": uuid.uuid4().hex[:20], "messages": [],
                 "panel_mid": 0, "timer": None, "cancelled": False}
        with _LOCK:
            _STATES[uid] = state
        result = tg("sendMessage", {
            "chat_id": cid,
            "text": "FAKE POST\n\nForward one or more channel posts here. A confirmation appears 1 second after your latest forwarded post.",
        })
        if not result.get("ok"):
            print(f"FAKE START NOTICE ERROR uid={uid}: {result}", flush=True)
        return True

    if not state:
        return False

    if command or text.lower() in {"cancel", "stop"}:
        _cancel_state(tg, uid, state)
        return False

    source = _source_post(msg)
    if not source:
        tg("sendMessage", {
            "chat_id": cid,
            "text": "I couldn't read the original channel post from this forward. Please use Telegram's Forward option (with the forward tag visible). The /fake_buttons session is still active.",
        })
        return True

    with _LOCK:
        if _STATES.get(uid) is not state or state.get("cancelled"):
            return True
        # Keep the original channel locator, not the forwarded copy's DM message_id.
        if source not in state["messages"]:
            state["messages"].append(source)
        _schedule_confirmation(tg, uid, state)
        count = len(state["messages"])
    # The forwarded DM copy has served its purpose: only the original channel
    # post locator is retained, so clean this consumed input message.
    _delete(tg, cid, int(msg.get("message_id") or 0))
    print(f"FAKE MESSAGE RECEIVED uid={uid} source_chat={source['chat_id']} source_message={source['message_id']} count={count}", flush=True)
    return True


def handle_callback(cq, tg, is_admin, admin_ids):
    data = str(cq.get("data") or "")
    if not data.startswith("fake:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    chat_id = int((message.get("chat") or {}).get("id") or 0)
    mid = int(message.get("message_id") or 0)
    if uid not in admin_ids or not is_admin(uid) or str((message.get("chat") or {}).get("type") or "") != "private":
        tg("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Not authorized.", "show_alert": True})
        return True

    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    token = parts[2] if len(parts) > 2 else ""
    with _LOCK:
        state = _STATES.get(uid)
        valid = bool(state and token and state.get("token") == token)
    if not valid:
        tg("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "This confirmation has expired."})
        return True

    if action == "cancel":
        _cancel_state(tg, uid, state)
        tg("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Cancelled."})
        _delete(tg, chat_id, mid)
        return True

    if action != "done":
        tg("answerCallbackQuery", {"callback_query_id": cq.get("id")})
        return True

    timer = state.get("timer")
    if timer:
        timer.cancel()
    with _LOCK:
        if _STATES.get(uid) is not state:
            tg("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Already processed."})
            return True
        source_posts = list(state.get("messages") or [])
        _STATES.pop(uid, None)
        state["cancelled"] = True

    tg("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Applying buttons to original posts..."})
    tg("editMessageText", {
        "chat_id": chat_id, "message_id": mid,
        "text": f"Processing {len(source_posts)} original channel post(s)...",
        "reply_markup": {"inline_keyboard": []},
    })

    succeeded = 0
    failed = []
    for source in source_posts:
        payload = {
            "chat_id": int(source["chat_id"]),
            "message_id": int(source["message_id"]),
            "reply_markup": {"inline_keyboard": BUTTONS},
        }
        try:
            result = tg("editMessageReplyMarkup", payload)
        except Exception as exc:
            result = {"ok": False, "description": str(exc)}
        if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
            succeeded += 1
        else:
            reason = str(result.get("description") or "Telegram rejected the edit")[:180]
            failed.append(f"{source['chat_id']}/{source['message_id']}: {reason}")

    summary = f"Done. Added buttons to {succeeded}/{len(source_posts)} original channel post(s)."
    if failed:
        summary += "\n\nCould not edit these posts (check that the bot is an admin with Edit Messages permission):\n" + "\n".join(failed[:5])
    tg("editMessageText", {
        "chat_id": chat_id, "message_id": mid, "text": summary, "_ui_success": not failed,
        "reply_markup": {"inline_keyboard": []},
    })
    return True


def cleanup_transients(tg, uid, preserve_state=False):
    if preserve_state:
        return
    with _LOCK:
        state = _STATES.get(int(uid))
    if state:
        _cancel_state(tg, int(uid), state)
