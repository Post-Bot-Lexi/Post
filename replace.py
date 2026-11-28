"""Safe same-message replacement workflow for /replace."""
import copy
import threading

_LOCK = threading.RLock()
_STATES = {}


def _delete(tg, chat_id, message_id):
    if chat_id and message_id:
        try:
            tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})
        except Exception:
            pass


def _send(tg, chat_id, text, state=None, reply_markup=None):
    payload = {"chat_id": int(chat_id), "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = tg("sendMessage", payload)
    if result.get("ok") and state is not None:
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state.setdefault("bot_messages", []).append(mid)
    return result


def _cleanup(tg, uid, state, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    for mid in list(state.get("bot_messages") or []):
        _delete(tg, uid, mid)
    state["bot_messages"] = []


def _source(msg):
    origin = msg.get("forward_origin") or {}
    if origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        return chat.get("id"), origin.get("message_id")
    if origin.get("type") == "chat":
        sender_chat = origin.get("sender_chat") or {}
        return sender_chat.get("id"), origin.get("message_id")
    chat = msg.get("forward_from_chat") or {}
    return chat.get("id"), msg.get("forward_from_message_id")


def _media(msg):
    photos = msg.get("photo") or []
    if photos:
        best = max(photos, key=lambda p: int(p.get("file_size") or 0))
        return {"type": "photo", "media": best.get("file_id")}
    for kind in ("video", "animation", "audio", "document"):
        obj = msg.get(kind) or {}
        if obj.get("file_id"):
            return {"type": kind, "media": obj["file_id"]}
    return None


def _entities(msg):
    return msg.get("entities") or msg.get("caption_entities") or []


def _is_media(msg):
    return bool(_media(msg) or msg.get("voice") or msg.get("video_note") or msg.get("sticker"))


def _source_edit_permission(tg, source_chat):
    info = tg("getChat", {"chat_id": int(source_chat)})
    if not info.get("ok"):
        return False, str(info.get("description") or "Telegram could not access the source chat.")
    chat = info.get("result") or {}
    if str(chat.get("type") or "") != "channel":
        return False, "In-place replacement supports channel posts. Telegram bots cannot edit other users' group messages."
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not me.get("ok") or not bot_id:
        return False, "Telegram could not verify the bot account."
    member = tg("getChatMember", {"chat_id": int(source_chat), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access the source channel.")
    result = member.get("result") or {}
    status = str(result.get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in the source channel."
    if status != "creator" and result.get("can_edit_messages") is False:
        return False, "Bot needs Edit Messages permission in the source channel."
    return True, ""


def _edit(tg, source_chat, source_mid, new_msg, original_kind=None):
    """Edit in place only. Never delete or send a replacement message."""
    chat_id, message_id = int(source_chat), int(source_mid)
    new_text = new_msg.get("text")
    new_caption = new_msg.get("caption")
    media = _media(new_msg)
    markup = new_msg.get("reply_markup")
    original_is_media = False

    # The original message is inspected via forward metadata supplied by Telegram.
    # Its type is stored during source selection when available.
    original_is_media = original_kind in {"photo", "video", "animation", "audio", "document"}

    if media:
        if not original_is_media:
            return {"ok": False, "description": "Telegram cannot turn a text message into media while keeping the same message ID."}
        payload_media = dict(media)
        if new_caption is not None:
            payload_media["caption"] = new_caption[:1024]
            entities = new_msg.get("caption_entities") or []
            if entities:
                payload_media["caption_entities"] = entities
        if markup is not None:
            payload = {"chat_id": chat_id, "message_id": message_id, "media": payload_media, "reply_markup": markup}
        else:
            payload = {"chat_id": chat_id, "message_id": message_id, "media": payload_media}
        method = "editMessageMedia"
    elif new_text is not None:
        if original_is_media:
            return {"ok": False, "description": "Telegram cannot turn a media message into a text-only message while keeping the same message ID. Send media with a caption instead."}
        payload = {"chat_id": chat_id, "message_id": message_id, "text": new_text}
        entities = new_msg.get("entities") or []
        if entities:
            payload["entities"] = entities
        if markup is not None:
            payload["reply_markup"] = markup
        method = "editMessageText"
    elif new_caption is not None:
        if not original_is_media:
            return {"ok": False, "description": "The original message is not media, so its caption cannot be edited."}
        payload = {"chat_id": chat_id, "message_id": message_id, "caption": new_caption[:1024]}
        entities = new_msg.get("caption_entities") or []
        if entities:
            payload["caption_entities"] = entities
        if markup is not None:
            payload["reply_markup"] = markup
        method = "editMessageCaption"
    else:
        return {"ok": False, "description": "The new message has no supported text or media. Please send text, a photo, a video, an animation, audio, or a document."}

    result = tg(method, payload)
    if result.get("ok"):
        return result
    description = str(result.get("description") or "Telegram edit failed.")
    # Do not fall back to copyMessage/sendMessage: that would change the message ID.
    return {"ok": False, "description": description}


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""

    if command == "/replace":
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            if chat.get("type") == "private":
                _send(tg, uid, "Only configured admins can use /replace.")
            return True
        with _LOCK:
            previous = _STATES.pop(uid, None)
            if previous:
                _cleanup(tg, uid, previous)
            state = {"step": "source", "bot_messages": []}
            _STATES[uid] = state
            _send(tg, uid, "REPLACE MESSAGE\n\nForward the original channel post. The bot must be an admin in the channel with Edit Messages permission. Other users' group messages cannot be edited in place. It will edit the same message ID; it will not delete or repost. Use /cancel to stop.", state)
        return True

    with _LOCK:
        state = _STATES.get(uid)
        if not state:
            return False
        if command in {"/cancel", "/stop"} or text.lower() == "cancel":
            _cleanup(tg, uid, state, mid)
            _STATES.pop(uid, None)
            _send(tg, uid, "Replacement cancelled. The original message was not changed.")
            return True

        if state["step"] == "source":
            source_chat, source_mid = _source(msg)
            if not source_chat or not source_mid:
                _send(tg, uid, "Please forward the original message directly from its source chat. Copied or hidden-source forwards cannot be used.", state)
                _delete(tg, cid, mid)
                return True
            allowed, reason = _source_edit_permission(tg, source_chat)
            if not allowed:
                _send(tg, uid, "Source permission check failed: " + reason + " Forward a channel post where the bot has Edit Messages permission.", state)
                _delete(tg, cid, mid)
                return True
            state["source_chat"] = int(source_chat)
            state["source_mid"] = int(source_mid)
            source_media = _media(msg)
            state["original_kind"] = source_media["type"] if source_media else ("text" if msg.get("text") is not None else "text")
            state["step"] = "new"
            _cleanup(tg, uid, state, mid)
            _send(tg, uid, "SOURCE SAVED\n\nNow send the new message. You can send text, a photo, video, animation, audio, or a document with an optional caption. The new content must be compatible with the original message type to preserve its message ID. Inline buttons cannot be added from this message; the original message keyboard is not changed.", state)
            return True

        if state["step"] == "new":
            if not (msg.get("text") is not None or msg.get("caption") is not None or _media(msg)):
                _send(tg, uid, "Unsupported message type. Please send text or supported media with an optional caption.", state)
                _delete(tg, cid, mid)
                return True
            # We cannot safely infer the original type from a forward alone. Try the
            # correct edit method based on new content, and never fall back to posting.
            new_msg = copy.deepcopy(msg)
            media = _media(new_msg)
            if media:
                # editMessageMedia is valid only if the original was also media.
                # Telegram will reject incompatible types without changing the source.
                original_kind = media["type"]
            else:
                original_kind = "text"
            result = _edit(tg, state["source_chat"], state["source_mid"], new_msg, state.get("original_kind"))
            _cleanup(tg, uid, state, mid)
            _STATES.pop(uid, None)
            if result.get("ok"):
                _send(tg, uid, "SUCCESS\n\nThe original message was edited in place. Its message ID was preserved.")
            else:
                _send(tg, uid, "REPLACEMENT FAILED\n\nTelegram did not allow this edit, so the original message was left in place. No replacement message was posted.\n\nReason: " + str(result.get("description") or "Unknown Telegram error"))
            return True
    return False
