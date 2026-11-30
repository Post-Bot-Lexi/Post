"""Delete an inclusive message-ID range from a channel, one message at a time."""
import html
import math
import re
from urllib.parse import urlparse
import threading
import time

_LOCK = threading.RLock()
_STATES = {}
_MAX_RANGE_MESSAGES = 5000
_RESULT_MESSAGES = {}


def _delete(tg, chat_id, message_id):
    if chat_id and message_id:
        try:
            return tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})
        except Exception as exc:
            return {"ok": False, "description": str(exc)}
    return {"ok": False, "description": "Missing chat or message ID."}


def _prompt(tg, uid, state, text, reply_markup=None):
    payload = {"chat_id": int(uid), "text": "<i>" + html.escape(str(text or "")) + "</i>", "parse_mode": "HTML"}
    # Use a native reply keyboard for this multi-step feature so the global
    # panel router does not rewrite sends as edits of stale panels.
    payload["reply_markup"] = reply_markup if reply_markup is not None else {"remove_keyboard": True}
    result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state.setdefault("bot_messages", []).append(mid)
    return result


def cleanup_transients(tg, uid, preserve_state=False):
    """Clean stale workflow messages, optionally preserving an active message flow.

    Incoming messages preserve state until the feature validates the next step.
    Navigation callbacks and unrelated callers use the default to cancel stale
    workflow state and remove its prompts.
    """
    uid = int(uid)
    with _LOCK:
        message_ids = list(_RESULT_MESSAGES.pop(uid, []) or [])
        state = _STATES.get(uid)
        if state and not preserve_state:
            message_ids.extend(list(state.get("bot_messages") or []))
            if state.get("step") != "deleting" and _STATES.get(uid) is state:
                _STATES.pop(uid, None)
    for mid in dict.fromkeys(int(value) for value in message_ids if int(value or 0) > 0):
        _delete(tg, uid, mid)


def _cleanup(tg, uid, state, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    for mid in list(state.get("bot_messages") or []):
        _delete(tg, uid, mid)
    state["bot_messages"] = []


def _source_message(msg, tg=None, text=None):
    """Resolve a source post from a forward or a public/private t.me message link."""
    candidates = []
    origin = msg.get("forward_origin") or {}
    if isinstance(origin, dict) and origin.get("type") == "channel":
        candidates.append((origin.get("chat") or {}, origin.get("message_id")))
    external = msg.get("external_reply") or {}
    external_origin = external.get("origin") or {}
    if isinstance(external_origin, dict) and external_origin.get("type") == "channel":
        candidates.append((external_origin.get("chat") or {}, external_origin.get("message_id")))
    candidates.append((msg.get("forward_from_chat") or {}, msg.get("forward_from_message_id")))
    for chat, raw_mid in candidates:
        try:
            chat_id, message_id = int((chat or {}).get("id")), int(raw_mid)
        except (TypeError, ValueError):
            continue
        if str((chat or {}).get("type") or "channel") in {"channel", "supergroup", "group"}:
            return chat_id, message_id

    raw_text = str(text if text is not None else (msg.get("text") or msg.get("caption") or ""))
    # Telegram text_link entities may hide the actual URL behind display text.
    candidates_from_entities = [
        str(entity.get("url") or "")
        for entity in (msg.get("entities") or msg.get("caption_entities") or [])
        if entity.get("type") == "text_link" and entity.get("url")
    ]
    pattern = r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>]+"
    links = candidates_from_entities + re.findall(pattern, raw_text, re.I)
    for candidate in links:
        parsed = urlparse(candidate if "://" in candidate else "https://" + candidate)
        parts = [part for part in parsed.path.split("/") if part]
        try:
            if len(parts) >= 3 and parts[0] == "c" and parts[1].isdigit() and parts[2].isdigit():
                return int("-100" + parts[1]), int(parts[2])
            if len(parts) >= 3 and parts[0] == "s":
                username, raw_mid = parts[1], parts[2]
            elif len(parts) >= 2:
                username, raw_mid = parts[0], parts[1]
            else:
                continue
            if not raw_mid.isdigit() or username.startswith("+") or username == "joinchat" or tg is None:
                continue
            chat_result = tg("getChat", {"chat_id": "@" + username})
            if chat_result.get("ok"):
                chat = chat_result.get("result") or {}
                if chat.get("type") in {"channel", "supergroup", "group"}:
                    return int(chat.get("id")), int(raw_mid)
        except (TypeError, ValueError, IndexError):
            continue
    return None, None

def _check_delete_permission(tg, chat_id):
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id")) or 0)
    if not me.get("ok") or not bot_id:
        return False, "Could not verify the bot account with Telegram."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this source chat.")
    info = member.get("result") or {}
    status = str(info.get("status") or "")
    if status == "creator":
        return True, ""
    if status != "administrator":
        return False, "Bot must be an administrator in the source channel/group."
    if info.get("can_delete_messages") is not True:
        return False, "Bot needs the Delete Messages permission in the source channel/group."
    return True, ""


def _is_already_absent(result):
    description = str((result or {}).get("description") or "").lower()
    return any(phrase in description for phrase in (
        "message to delete not found",
        "message_id_invalid",
        "message identifier is not specified",
    ))


def _delete_one(tg, chat_id, mid):
    """Retry Telegram flood waits before moving to the next selected message."""
    attempts = 0
    while True:
        result = _delete(tg, chat_id, mid)
        if (result or {}).get("ok"):
            return mid, "deleted", ""
        if _is_already_absent(result):
            return mid, "missing", ""

        params = (result or {}).get("parameters") or {}
        description = str((result or {}).get("description") or "Telegram rejected deletion")
        if int((result or {}).get("error_code") or 0) != 429 and params.get("retry_after") is None:
            return mid, "failed", description
        if attempts >= 5:
            return mid, "failed", description
        try:
            delay = max(1, math.ceil(float(params.get("retry_after") or 1)))
        except (TypeError, ValueError):
            delay = 1
        time.sleep(delay)
        attempts += 1


def _run_delete(tg, uid, state, chat_id, first_id, last_id):
    first_id, last_id = int(first_id), int(last_id)
    if (
        not int(chat_id or 0)
        or first_id <= 0
        or last_id < first_id
        or last_id - first_id + 1 > _MAX_RANGE_MESSAGES
    ):
        raise ValueError("Refusing to delete an invalid or oversized message range.")
    try:
        chat_result = tg("getChat", {"chat_id": int(chat_id)})
        chat_data = (chat_result.get("result") or {}) if chat_result.get("ok") else {}
        target_name = str(chat_data.get("title") or chat_data.get("username") or chat_data.get("first_name") or chat_id)
    except Exception:
        target_name = str(chat_id)

    deleted = missing = 0
    failed = []
    for mid in range(first_id, last_id + 1):
        try:
            _, status, error = _delete_one(tg, chat_id, mid)
        except Exception as exc:
            status, error = "failed", str(exc)
        if status == "deleted":
            deleted += 1
        elif status == "missing":
            missing += 1
        else:
            failed.append((mid, error))
    lines = [
        "📊 Reports",
        "Delete task complete.",
        f"Target: {target_name}",
        f"Deleted: {deleted}",
        f"Already missing: {missing}",
        f"Failed: {len(failed)}",
    ]
    if failed:
        lines.append("Failed message IDs: " + ", ".join(str(mid) for mid, _ in failed[:30]))
        for mid, error in failed[:5]:
            lines.append("Message {}: {}".format(mid, error[:180]))
        if len(failed) > 5:
            lines.append("Additional failure details omitted: {}".format(len(failed) - 5))
        lines.append(
            "Telegram does not allow deleting messages older than 48 hours or certain service messages."
        )
    report_text = "\n".join(lines)
    processing_mid = int(state.get("processing_message_id") or 0)
    sent = tg("editMessageText", {
        "chat_id": int(uid),
        "message_id": processing_mid,
        "text": report_text,
        "_bypass_active_panel_router": True,
    }) if processing_mid else tg("sendMessage", {
        "chat_id": int(uid),
        "text": report_text,
        "_bypass_active_panel_router": True,
    })
    if not sent.get("ok"):
        print(f"EMPTY REPORT PANEL EDIT FAILED uid={uid} message_id={processing_mid}: {sent}", flush=True)
        sent = tg("sendMessage", {
            "chat_id": int(uid),
            "text": report_text,
            "_bypass_active_panel_router": True,
        })
    result_ids = []
    if sent.get("ok"):
        result_mid = int((sent.get("result") or {}).get("message_id") or 0)
        if result_mid:
            result_ids.append(result_mid)
    with _LOCK:
        _RESULT_MESSAGES[int(uid)] = result_ids
        if _STATES.get(uid) is state:
            _STATES.pop(uid, None)


def handle_callback(cq, tg, is_admin, admin_ids):
    """Handle the final destructive-action confirmation for an Empty range."""
    data = str(cq.get("data") or "")
    if not data.startswith("empty:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    chat = (cq.get("message") or {}).get("chat") or {}
    if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
        return True
    with _LOCK:
        state = _STATES.get(uid)
        if not state or state.get("step") != "confirm":
            return True
        if data == "empty:cancel":
            _cleanup(tg, uid, state)
            _STATES.pop(uid, None)
            tg("sendMessage", {
                "chat_id": uid,
                "text": "Delete task cancelled. No source messages were changed.",
                "reply_markup": {"remove_keyboard": True},
            })
            return True
        if data != "empty:confirm":
            return True
        source_id = int(state.get("source_chat_id") or 0)
        first_id = int(state.get("first_message_id") or 0)
        last_id = int(state.get("last_message_id") or 0)
        if not source_id or not first_id or last_id < first_id or last_id - first_id + 1 > _MAX_RANGE_MESSAGES:
            _cleanup(tg, uid, state)
            _STATES.pop(uid, None)
            tg("sendMessage", {"chat_id": uid, "text": "Delete confirmation expired. Start /empty again."})
            return True
        try:
            permitted, reason = _check_delete_permission(tg, source_id)
        except Exception as exc:
            print(f"EMPTY CONFIRM PERMISSION CHECK ERROR uid={uid} source={source_id}: {exc}", flush=True)
            permitted, reason = False, "Could not verify Delete Messages permission with Telegram."
        if not permitted:
            _prompt(
                tg,
                uid,
                state,
                "Permission check failed: " + reason + " No source messages were deleted. Restore the permission and confirm again, or cancel.",
                {"keyboard": [["CONFIRM DELETE", "CANCEL"]], "resize_keyboard": True},
            )
            return True
        _cleanup(tg, uid, state)
        state["step"] = "deleting"
        processing = tg("sendMessage", {
            "chat_id": uid,
            "text": "DELETE IN PROGRESS\n\nYour confirmed range is being processed.",
            "_bypass_active_panel_router": True,
        })
        state["processing_message_id"] = int((processing.get("result") or {}).get("message_id") or 0) if processing.get("ok") else 0
        threading.Thread(
            target=_run_delete,
            args=(tg, uid, state, source_id, first_id, last_id),
            daemon=True,
            name=f"empty-delete-{uid}",
        ).start()
    return True


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    cleanup_transients(tg, uid, preserve_state=True)
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    with _LOCK:
        state = _STATES.get(uid)
        if command == "/reset" and state:
            state["count"] = 0
            _delete(tg, cid, mid)
            _prompt(tg, uid, state, "✅ Pending count variables reset.")
            return True
        if command == "/empty":
            if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
                if chat.get("type") == "private":
                    tg("sendMessage", {"chat_id": cid, "text": "⛔ Only configured admins can use /empty in private chat."})
                return True
            if state:
                _cleanup(tg, uid, state)
            _delete(tg, cid, mid)
            state = {"step": "first", "bot_messages": []}
            _STATES[uid] = state
            _prompt(tg, uid, state, "Forward the FIRST and LAST messages or send their Telegram links. Both messages must be from the same channel. The bot must be an admin in the source channel with Delete Messages permission. Send /cancel to stop.", {"remove_keyboard": True})
            return True
        if command == "/cancel" and state:
            _cleanup(tg, uid, state, mid)
            _STATES.pop(uid, None)
            _prompt(tg, uid, {"bot_messages": []}, "Delete task cancelled.", {"remove_keyboard": True})
            return True
        if command.startswith("/") and state:
            # Let other bot commands/navigation run, but never leave /empty's
            # in-memory range selection armed in the background.
            _cleanup(tg, uid, state)
            _STATES.pop(uid, None)
            return False
        if not state:
            return False
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            return False
        if state.get("step") == "confirm":
            small_caps = str.maketrans({'ᴀ':'a','ʙ':'b','ᴄ':'c','ᴅ':'d','ᴇ':'e','ғ':'f','ɢ':'g','ʜ':'h','ɪ':'i','ᴊ':'j','ᴋ':'k','ʟ':'l','ᴍ':'m','ɴ':'n','ᴏ':'o','ᴘ':'p','ʀ':'r','ѕ':'s','ᴛ':'t','ᴜ':'u','ᴠ':'v','ᴡ':'w','ʏ':'y','ᴢ':'z'})
            normalized = re.sub(r'[^a-z]+', ' ', text.translate(small_caps).casefold()).strip()
            if normalized in {"confirm delete", "confirm", "delete"}:
                _delete(tg, cid, mid)
                handle_callback({"data": "empty:confirm", "from": msg.get("from") or {},
                    "message": {"chat": {"type": "private"}}}, tg, is_admin, admin_ids)
                return True
            if normalized in {"cancel", "cancel delete"}:
                handle_callback({"data": "empty:cancel", "from": msg.get("from") or {},
                    "message": {"chat": {"type": "private"}}}, tg, is_admin, admin_ids)
                _delete(tg, cid, mid)
                return True
            _delete(tg, cid, mid)
            _prompt(tg, uid, state, "Choose CONFIRM DELETE or CANCEL from the keyboard.",
                    {"keyboard": [["CONFIRM DELETE", "CANCEL"]], "resize_keyboard": True})
            return True
        try:
            source_id, message_id = _source_message(msg, tg=tg, text=text)
        except Exception as exc:
            print(f"EMPTY LINK RESOLUTION ERROR uid={uid} message={mid}: {exc}", flush=True)
            source_id, message_id = None, None
        if source_id is None:
            _delete(tg, cid, mid)
            _prompt(
                tg, uid, state,
                "Could not understand the message link. Send a public link such as https://t.me/channel/123 or a private link such as https://t.me/c/123456789/123, or forward the original message."
            )
            return True
        try:
            ok, reason = _check_delete_permission(tg, source_id)
        except Exception as exc:
            print(f"EMPTY PERMISSION CHECK ERROR uid={uid} source={source_id}: {exc}", flush=True)
            ok, reason = False, "Could not verify the source channel permissions with Telegram. Make the bot an admin in the channel and try again."
        if not ok:
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "Source permission check failed: " + reason, {"remove_keyboard": True})
            return True
        if state.get("step") == "first":
            state["source_chat_id"] = source_id
            state["first_message_id"] = message_id
            state["step"] = "last"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "Now forward the LAST message from the same channel or send its Telegram link.", {"remove_keyboard": True})
            return True
        if state.get("step") == "last":
            first_id = int(state.get("first_message_id") or 0)
            if source_id != int(state.get("source_chat_id") or 0) or message_id < first_id:
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "Forward the LAST message from the same channel or send its link. Its link/message ID must come after the first message.", {"remove_keyboard": True})
                return True
            selected_count = message_id - first_id + 1
            if selected_count > _MAX_RANGE_MESSAGES:
                _cleanup(tg, uid, state, mid)
                _prompt(
                    tg, uid, state,
                    f"Selected range has {selected_count} messages. Maximum per task is {_MAX_RANGE_MESSAGES}. Choose a smaller range.",
                    {"remove_keyboard": True},
                )
                state["step"] = "last"
                return True
            _cleanup(tg, uid, state, mid)
            state["last_message_id"] = int(message_id)
            state["step"] = "confirm"
            _prompt(
                tg, uid, state,
                f"REVIEW DELETE RANGE\n\nMessages selected: {selected_count}\nSource chat ID: {source_id}\nMessage IDs: {first_id}–{message_id}\n\nThis action cannot be undone. Confirm only if this is the exact range.",
                {"keyboard": [["CONFIRM DELETE", "CANCEL"]], "resize_keyboard": True},
            )
            return True
        return True
