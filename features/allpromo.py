"""One-message broadcast to an explicitly supplied, unbounded list of chat IDs."""
import copy
import html
import re
import threading

from core import telegram_limits
from features import forward as _forward_feature

_LOCK = threading.RLock()
_STATES = {}
_PENDING = None
_SMALL_CAPS_MAP = {
    "a": "ᴀ", "b": "ʙ", "c": "ᴄ", "d": "ᴅ", "e": "ᴇ", "f": "ғ",
    "g": "ɢ", "h": "ʜ", "i": "ɪ", "j": "ᴊ", "k": "ᴋ", "l": "ʟ",
    "m": "ᴍ", "n": "ɴ", "o": "ᴏ", "p": "ᴘ", "q": "ǫ", "r": "ʀ",
    "s": "ꜱ", "t": "ᴛ", "u": "ᴜ", "v": "ᴠ", "w": "ᴡ", "x": "ˣ",
    "y": "ʏ", "z": "ᴢ",
}
_SMALL_CAPS = str.maketrans({
    **_SMALL_CAPS_MAP,
    **{letter.upper(): small for letter, small in _SMALL_CAPS_MAP.items()},
})


def _small_caps(value):
    return re.sub(r"[A-Za-z]+", lambda match: match.group(0).translate(_SMALL_CAPS), str(value or ""))


def _is_admin(uid, is_admin, admin_ids):
    try:
        if callable(is_admin) and is_admin(int(uid)):
            return True
    except Exception:
        pass
    try:
        return int(uid) in {int(value) for value in (admin_ids or set())}
    except Exception:
        return False


def _is_private(msg):
    return str((msg.get("chat") or {}).get("type") or "") == "private"


def _parse_chat_ids(value):
    """Parse every comma-separated chat ID, preserving its supplied sign and order."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Send at least one chat ID, separated by commas.")
    tokens = raw.split(",")
    result = []
    seen = set()
    for index, token in enumerate(tokens, 1):
        token = token.strip()
        if not token or not re.fullmatch(r"[+-]?\d+", token):
            raise ValueError("Chat ID #{} is invalid. Send only comma-separated numeric chat IDs.".format(index))
        chat_id = int(token)
        if chat_id == 0:
            raise ValueError("Chat ID cannot be 0.")
        if chat_id not in seen:
            seen.add(chat_id)
            result.append(chat_id)
    if not result:
        raise ValueError("Send at least one valid chat ID.")
    return result


def _prompt(tg, uid, state, message):
    text = "<i>{}</i>".format(html.escape(str(message or "")))
    result = tg("sendMessage", {"chat_id": int(uid), "text": text, "parse_mode": "HTML"})
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state.setdefault("bot_messages", []).append(mid)
    else:
        print("ALLPROMO PROMPT FAILED uid={}: {}".format(uid, result), flush=True)
    return result


def _panel_text(message):
    return "<b><u>ALL PROMO</u></b>\n\n<i>{}</i>".format(html.escape(str(message or "")))


def _panel(tg, uid, state, message, buttons=None):
    payload = {
        "chat_id": int(uid),
        "text": _panel_text(message),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": buttons or []},
    }
    current = int(state.get("panel_message_id") or 0)
    if current:
        result = tg("editMessageText", dict(payload, message_id=current))
        description = str(result.get("description") or "").lower()
        if result.get("ok") or "message is not modified" in description:
            return result if result.get("ok") else {"ok": True, "result": {"message_id": current}}
        print("ALLPROMO PANEL EDIT FAILED uid={} message_id={}: {}".format(uid, current, result), flush=True)
        return result
    result = tg("sendMessage", payload)
    if result.get("ok"):
        mid = int((result.get("result") or {}).get("message_id") or 0)
        if mid:
            state["panel_message_id"] = mid
            state.setdefault("bot_messages", []).append(mid)
    else:
        print("ALLPROMO PANEL SEND FAILED uid={}: {}".format(uid, result), flush=True)
    return result


def _source_markup(msg):
    markup = msg.get("reply_markup")
    if isinstance(markup, dict) and markup.get("inline_keyboard"):
        return {"inline_keyboard": copy.deepcopy(markup["inline_keyboard"])}
    try:
        source_chat_id, source_message_id = _forward_feature._source_channel_message(msg)
    except Exception:
        source_chat_id, source_message_id = None, None
    if source_chat_id is not None and source_message_id is not None:
        try:
            markup = _forward_feature._cached_source_markup(source_chat_id, source_message_id)
        except Exception as exc:
            print("ALLPROMO SOURCE KEYBOARD LOOKUP ERROR chat={} message={}: {}".format(
                source_chat_id, source_message_id, exc
            ), flush=True)
        if isinstance(markup, dict) and markup.get("inline_keyboard"):
            return copy.deepcopy(markup)
    return None


def _copy_one(tg, uid, source_mid, destination_id, source_markup, cancel_event):
    """Copy once; retry only explicit Telegram flood-wait rejections (never ambiguous failures)."""
    payload = {
        "chat_id": int(destination_id),
        "from_chat_id": int(uid),
        "message_id": int(source_mid),
    }
    if source_markup and source_markup.get("inline_keyboard"):
        payload["reply_markup"] = _forward_feature._preserve_inline_button_labels(source_markup)
    try:
        with telegram_limits.cancellable(cancel_event):
            result = telegram_limits.call(tg, "copyMessage", payload, cancel_event=cancel_event)
    except telegram_limits.OperationCancelled:
        return "cancelled", "Cancelled during Telegram flood wait."
    if result.get("ok") and (result.get("result") or {}).get("message_id"):
        return "ok", ""
    if not 400 <= int(result.get("error_code") or 0) < 500:
        return "review", "Telegram did not confirm delivery."
    return "failed", str(result.get("description") or "Telegram copy failed")[:240]


def _cancel(state):
    event = state.get("cancel_event")
    if event is not None:
        event.set()
    if state.get("checkpoint") and _PENDING is not None:
        _PENDING.delete_one(state["checkpoint"])


def _checkpoint(uid, state, progress):
    """Claim each recipient before sending. Only confirmed offsets and 429s are replayable."""
    def transition(deadline):
        if _PENDING is None:
            return
        with _LOCK:
            if state["cancel_event"].is_set() or _STATES.get(uid) is not state:
                raise telegram_limits.OperationCancelled()
            key = state.get("checkpoint")
            if deadline is None:
                result = _PENDING.update_one(dict(key, waiting=True), {"$set": {"waiting": False}})
                if not result.matched_count:
                    raise telegram_limits.OperationCancelled()
                return

            offset = progress.get("offset", 0)
            next_key = {"_id": uid, "source_mid": progress["source_mid"], "retry_at": deadline, "offset": offset}
            if key is None:
                row = dict(progress, **next_key, waiting=True, panel_message_id=state.get("panel_message_id"),
                           bot_messages=state.get("bot_messages", []))
                _PENDING.replace_one({"_id": uid}, row, upsert=True)
            else:
                fields = dict(offset=offset, delivered=progress["delivered"], waiting=True, retry_at=deadline)
                if len(progress["failed"]) != state.get("saved_failures", 0):
                    fields["failed"] = progress["failed"]
                result = _PENDING.update_one(dict(key, waiting=False), {"$set": fields})
                if not result.matched_count:
                    raise telegram_limits.OperationCancelled()
            state["saved_failures"] = len(progress.get("failed", []))
            state["checkpoint"] = next_key
    return transition


def recover_pending(tg, is_admin, admin_ids, collection):
    global _PENDING
    _PENDING = collection
    for uid in admin_ids:
        if not is_admin(uid):
            continue
        row = collection.find_one({"_id": uid})
        if not row:
            continue
        with _LOCK:
            if uid in _STATES:
                continue
            state = {"step": "sending", "cancel_event": threading.Event(),
                     "bot_messages": row["bot_messages"], "panel_message_id": row["panel_message_id"],
                     "checkpoint": {k: row[k] for k in ("_id", "source_mid", "retry_at", "offset")}}
            _STATES[uid] = state
            if not row["waiting"]:
                state["step"] = "review"
                destination = row["destinations"][row["offset"]]
                _panel(tg, uid, state, f"Delivery to {destination} is unconfirmed. Check that chat before retrying. "
                       f"Use /cancel to discard this queue. Confirmed deliveries: {row['delivered']}.")
                continue
            _start(tg, uid, state, row["source_mid"], row["destinations"], row["markup"], row)


def _start(tg, uid, state, source_mid, destinations, markup, saved=None):
    worker = threading.Thread(target=_run_delivery, daemon=True, name=f"allpromo-{uid}",
                              args=(tg, uid, state, source_mid, destinations, markup, saved))
    state["worker"] = worker
    worker.start()


def _run_delivery(tg, uid, state, source_mid, destinations, source_markup, saved=None):
    progress = saved or {"source_mid": source_mid, "destinations": destinations, "markup": source_markup,
                         "offset": 0, "delivered": 0, "failed": []}
    delivered = progress["delivered"]
    failed = progress["failed"]
    cancel_event = state["cancel_event"]
    total = len(destinations)
    checkpoint = _checkpoint(uid, state, progress)
    if saved:
        try:
            with telegram_limits.cancellable(cancel_event):
                telegram_limits.gate.wait("bot", until=saved["retry_at"])
        except telegram_limits.OperationCancelled:
            return
    else:
        _panel(tg, uid, state, f"Sending one exact copy to each of {total} selected chats.\nDelivered: 0/{total}.", [
            [{"text": _small_caps("Cancel"), "callback_data": "allpromo:cancel"}]
        ])
        try:
            checkpoint(0)
        except telegram_limits.OperationCancelled:
            return
    for offset in range(progress["offset"], total):
        index = offset + 1
        destination_id = destinations[offset]
        if cancel_event.is_set():
            break
        try:
            with telegram_limits.cancellable(cancel_event):
                telegram_limits.gate.wait("bot")
                checkpoint(None)
                with telegram_limits.operation(checkpoint=checkpoint):
                    status, error = _copy_one(tg, uid, source_mid, destination_id, source_markup, cancel_event)
        except telegram_limits.OperationCancelled:
            if not cancel_event.is_set():
                return
            break
        except Exception as exc:
            status, error = "review", type(exc).__name__
        if status == "review":
            state["step"] = "review"
            _panel(tg, uid, state, f"Delivery to {destination_id} paused. {error} "
                   "Check this chat before retrying. Use /cancel to discard the queue.")
            return
        if status == "cancelled":
            if not cancel_event.is_set():
                return
            break
        if status == "ok":
            delivered += 1
        elif status == "failed":
            failed.append((destination_id, error))
        progress.update(offset=index, delivered=delivered)
        try:
            checkpoint(0)
        except telegram_limits.OperationCancelled:
            if not cancel_event.is_set():
                return
            break
        if index % 20 == 0 and index < total:
            _panel(tg, uid, state, "Sending one exact copy to each selected chat.\nProcessed: {}/{}\nDelivered: {}\nFailed: {}.".format(
                index, total, delivered, len(failed)
            ), [[{"text": _small_caps("Cancel"), "callback_data": "allpromo:cancel"}]])
    with _LOCK:
        if _STATES.get(int(uid)) is not state:
            return
    cancelled = cancel_event.is_set()
    report = "Delivery cancelled.\n" if cancelled else "Delivery complete.\n"
    report += "Selected chats: {}\nDelivered: {}\nFailed: {}".format(total, delivered, len(failed))
    if failed:
        report += "\n\nFailed chat IDs:\n" + "\n".join(
            "{}: {}".format(chat_id, error) for chat_id, error in failed[:20]
        )
        if len(failed) > 20:
            report += "\nAdditional failures: {}".format(len(failed) - 20)
    if cancelled and delivered + len(failed) < total:
        report += "\nNot attempted: {}".format(total - delivered - len(failed))
    with _LOCK:
        if _STATES.get(int(uid)) is state:
            state["step"] = "finished"
    _panel(tg, uid, state, "Review the delivery totals and any failed chats in the report below.", [[{"text": _small_caps("Close"), "callback_data": "allpromo:close"}]])
    # Retain the offset through the final panel edit. Never replay a text send
    # whose acknowledgement may have been lost.
    with _LOCK:
        if _STATES.get(uid) is not state:
            return
        if state.get("checkpoint") and _PENDING is not None:
            removed = _PENDING.delete_one(state.pop("checkpoint"))
            if not removed.deleted_count and not cancelled:
                return
    _prompt(tg, uid, state, ("✨ " if not failed and not cancelled else "") + report)
    # Keep the original message if any destination failed or the job was cancelled,
    # so the admin can safely inspect it and manually retry only the failed targets.
    if not failed and not cancelled and delivered == total:
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": int(source_mid)})
        except Exception as exc:
            print("ALLPROMO SOURCE CLEANUP ERROR uid={} message={}: {}".format(uid, source_mid, exc), flush=True)


def cleanup_transients(tg, uid, preserve_state=False):
    uid = int(uid)
    with _LOCK:
        state = _STATES.get(uid)
        if not state:
            return
        if preserve_state:
            return
        _cancel(state)
        ids = list(state.get("bot_messages") or [])
        if _STATES.get(uid) is state:
            _STATES.pop(uid, None)
    for mid in dict.fromkeys(int(value) for value in ids if int(value or 0) > 0):
        try:
            tg("deleteMessage", {"chat_id": uid, "message_id": mid})
        except Exception as exc:
            print("ALLPROMO CLEANUP ERROR uid={} message={}: {}".format(uid, mid, exc), flush=True)


def handle_callback(cq, tg, is_admin, admin_ids, answer):
    data = str(cq.get("data") or "")
    if not data.startswith("allpromo:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    chat = (cq.get("message") or {}).get("chat") or {}
    if str(chat.get("type") or "") != "private" or not _is_admin(uid, is_admin, admin_ids):
        answer(cq.get("id"), "Not authorized.", True)
        return True
    with _LOCK:
        state = _STATES.get(uid)
        if not state:
            answer(cq.get("id"), "This All Promo panel has expired.", True)
            return True
        mid = (cq.get("message") or {}).get("message_id")
        if mid and state.get("panel_message_id") != mid:
            answer(cq.get("id"), "This All Promo panel has expired.", True)
            return True
        if data == "allpromo:cancel" and state.get("step") == "sending":
            _cancel(state)
            answer(cq.get("id"), "Cancellation requested.")
            return True
        if data == "allpromo:close" and state.get("step") == "finished":
            ids = list(state.get("bot_messages") or [])
            _STATES.pop(uid, None)
            answer(cq.get("id"), "Closed.")
            for mid in ids:
                try:
                    tg("deleteMessage", {"chat_id": uid, "message_id": int(mid)})
                except Exception:
                    pass
            return True
    answer(cq.get("id"), "This action is no longer available.", True)
    return True


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""

    with _LOCK:
        state = _STATES.get(uid)
        if command == "/allpromo":
            if str(chat.get("type") or "") != "private" or not _is_admin(uid, is_admin, admin_ids):
                if str(chat.get("type") or "") == "private":
                    _prompt(tg, cid, {"bot_messages": []}, "Only configured admins can use /allpromo in private chat.")
                return True
            if state:
                _cancel(state)
                old_message_ids = list(state.get("bot_messages") or [])
                _STATES.pop(uid, None)
                for old_mid in old_message_ids:
                    try:
                        tg("deleteMessage", {"chat_id": cid, "message_id": int(old_mid)})
                    except Exception:
                        pass
            state = {"step": "chats", "bot_messages": []}
            _STATES[uid] = state
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": cid, "message_id": mid})
                except Exception:
                    pass
            _prompt(tg, uid, state, "Send all destination chat IDs separated by commas. Positive and negative numeric IDs are accepted. There is no configured chat-count limit.")
            return True

        if not state:
            if (command == "/cancel" and not msg.get("superseding_workflow") and _PENDING is not None
                    and _is_private(msg) and _is_admin(uid, is_admin, admin_ids)):
                _PENDING.delete_one({"_id": uid})
            return False
        if command == "/cancel":
            _cancel(state)
            _STATES.pop(uid, None)
            ids = list(state.get("bot_messages") or [])
            for message_id in ids:
                try:
                    tg("deleteMessage", {"chat_id": uid, "message_id": int(message_id)})
                except Exception:
                    pass
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": cid, "message_id": mid})
                except Exception:
                    pass
            _prompt(tg, uid, {"bot_messages": []}, "All Promo cancelled.")
            return True
        if command.startswith("/"):
            _cancel(state)
            ids = list(state.get("bot_messages") or [])
            _STATES.pop(uid, None)
            for message_id in ids:
                try:
                    tg("deleteMessage", {"chat_id": uid, "message_id": int(message_id)})
                except Exception:
                    pass
            return False
        if str(chat.get("type") or "") != "private" or not _is_admin(uid, is_admin, admin_ids):
            return True
        if state.get("step") == "sending":
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": cid, "message_id": mid})
                except Exception:
                    pass
            _prompt(tg, uid, state, "The current one-message delivery is already running. Use the Cancel button if you need to stop it.")
            return True
        if state.get("step") == "finished":
            return False
        if state.get("step") == "chats":
            try:
                destinations = _parse_chat_ids(text)
            except ValueError as exc:
                _prompt(tg, uid, state, str(exc))
                return True
            state["destinations"] = destinations
            state["step"] = "message"
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": cid, "message_id": mid})
                except Exception:
                    pass
            _prompt(tg, uid, state, "✨ Saved {} unique destination(s). Send the message to copy to each chat.".format(len(destinations)))
            return True
        if state.get("step") == "message":
            if mid <= 0:
                return True
            destinations = list(state.get("destinations") or [])
            if not destinations:
                state["step"] = "chats"
                _prompt(tg, uid, state, "No destination chats are saved. Send the comma-separated chat ID list again.")
                return True
            source_markup = _source_markup(msg)
            state["step"] = "sending"
            state["cancel_event"] = threading.Event()
            _start(tg, uid, state, mid, destinations, source_markup)
            return True
    return False
