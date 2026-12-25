"""Owner-only helper for promoting a bounded list of users in one selected chat.

Telegram's Bot API cannot reliably resolve arbitrary personal @usernames to user IDs.
Numeric IDs are accepted directly; unresolved usernames can be completed with Telegram's
native user picker before the chat picker is shown.
"""
from features import destination_picker
import re
import threading
import time

_LOCK = threading.RLock()
_STATES = {}
_USERS_REQUEST_ID = 93103
_BOTS_REQUEST_ID = 93104
_CHANNEL_REQUEST_ID = 93101
_GROUP_REQUEST_ID = 93102

_STATE_TTL = 3600
_COLLECTION = None
def _collection():
    global _COLLECTION
    if _COLLECTION is not None: return _COLLECTION
    import sys
    main = sys.modules.get("bot")
    store = getattr(main, "supabase", None) if main else None
    raw_db = getattr(store, "raw_db", None) if store else None
    if raw_db is None: raise RuntimeError("MongoDB unavailable for temporary /add_admin state.")
    _COLLECTION = raw_db["addadmin_temporary_states"]
    try: _COLLECTION.create_index("expires_at", expireAfterSeconds=0, name="addadmin_state_ttl")
    except Exception as exc: print(f"ADDADMIN TTL INDEX WARNING: {exc}", flush=True)
    return _COLLECTION
def _state_get(uid):
    uid = int(uid)
    cached = _STATES.get(uid)
    if isinstance(cached, dict):
        return cached
    try:
        doc = _collection().find_one({"_id": uid, "expires_at": {"$gt": time.time()}})
        if doc and isinstance(doc.get("state"), dict):
            _STATES[uid] = doc["state"]
            return _STATES[uid]
    except Exception as exc:
        print(f"ADDADMIN STATE LOAD ERROR uid={uid}: {exc}", flush=True)
    return None


def _state_save(uid, state):
    uid = int(uid)
    _STATES[uid] = state
    try:
        _collection().update_one(
            {"_id": uid},
            {"$set": {"state": state, "expires_at": time.time() + _STATE_TTL}},
            upsert=True,
        )
    except Exception as exc:
        print(f"ADDADMIN STATE SAVE ERROR uid={uid}: {exc}", flush=True)


def _state_pop(uid):
    uid = int(uid)
    _STATES.pop(uid, None)
    try:
        _collection().delete_one({"_id": uid})
    except Exception as exc:
        print(f"ADDADMIN STATE DELETE ERROR uid={uid}: {exc}", flush=True)
def _prompt_send(tg, uid, text, markup=None):
    uid = int(uid)
    state = _STATES.get(uid, {})
    old_id = int(state.get("prompt_id") or 0)
    if markup and markup.get("keyboard") and state.get("step") == "chat_picker":
        return _show_targets(tg, uid, state, text)
    if old_id and markup and markup.get("inline_keyboard"):
        response = tg("editMessageText", {"chat_id": uid, "message_id": old_id, "text": text, "reply_markup": markup})
    else:
        response = _send(tg, uid, text, markup)
    if response.get("ok"):
        mid = (response.get("result") or {}).get("message_id")
        if mid and uid in _STATES:
            state["prompt_id"] = mid
            _state_save(uid, state)
            if old_id and old_id != mid:
                _remove(tg, uid, old_id)
    return response


def _send_reports(tg, uid, results):
    reports = list(results or ["No promotion results returned."])
    for index, report in enumerate(reports, 1):
        heading = "ADMIN PROMOTION REPORT ({}/{})\n".format(index, len(reports))
        chunks, current = [], heading
        for line in str(report or "").splitlines() or ["(empty report)"]:
            candidate = current + line + "\n"
            if len(candidate) > 3500 and current != heading:
                chunks.append(current.rstrip()); current = heading + line + "\n"
            elif len(candidate) > 3500:
                chunks.append(line[:3400]); current = heading
            else: current = candidate
        if current.strip(): chunks.append(current.rstrip())
        for chunk in chunks:
            response = tg("sendMessage", {"chat_id": int(uid), "text": chunk, "reply_markup": {"remove_keyboard": True}, "_bypass_active_panel_router": True})
            if not (response or {}).get("ok"): print(f"ADDADMIN REPORT SEND ERROR uid={uid} error={str((response or {}).get('description') or '')[:180]}", flush=True)


def _normalize_action_text(value):
    # Reply-keyboard labels may be rendered in Unicode small-caps by the
    # project's text styling. Telegram sends those exact glyphs back as text,
    # so normalize them before matching confirmation/cancel actions.
    small_caps = str.maketrans({
        "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ғ": "f", "ɢ": "g",
        "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l",
        "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ʀ": "r",
        "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w",
        "x": "x", "ʏ": "y", "ᴢ": "z",
    })
    normalized = str(value or "").translate(small_caps).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _send(tg, uid, text, markup=None):
    state = _STATES.get(int(uid), {})
    if markup and markup.get("keyboard") and state.get("step") == "chat_picker":
        return _show_targets(tg, uid, state, text)
    payload = {"chat_id": int(uid), "text": str(text), "_bypass_active_panel_router": True}
    if markup:
        payload["reply_markup"] = markup
    return tg("sendMessage", payload)


def _remove(tg, uid, mid):
    if mid:
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": int(mid)})
        except Exception:
            pass


def _parse_recipients(raw, tg=None):
    entries = [part.strip() for part in re.split(r"[\n,;]+", str(raw or "")) if part.strip()]
    if len(entries) > 25:
        raise ValueError("Maximum 25 usernames can be added at once.")
    names, invalid, seen = [], [], set()
    for entry in entries:
        name = entry.strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", name) or re.fullmatch(r"\d+", name):
            invalid.append(entry)
            continue
        if name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    if invalid:
        raise ValueError("Send usernames only (example: @username). Invalid: " + ", ".join(invalid[:8]))
    return names, []


def _username_refs(raw, tg=None):
    return {}


def _users_picker(max_quantity=10):
    quantity = max(1, min(10, int(max_quantity)))
    return {
        "keyboard": [[{
            "text": "Select Users",
            "request_users": {
                "request_id": _USERS_REQUEST_ID,
                "user_is_bot": False,
                "max_quantity": quantity,
                "request_name": True,
                "request_username": True,
            },
        }, {
            "text": "Select Bots",
            "request_users": {
                "request_id": _BOTS_REQUEST_ID,
                "user_is_bot": True,
                "max_quantity": quantity,
                "request_name": True,
                "request_username": True,
            },
        }]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def _chat_picker():
    return destination_picker.keyboard(
        {"request_ids": {"channel": _CHANNEL_REQUEST_ID, "group": _GROUP_REQUEST_ID}}, bot_member=False)


def _show_targets(tg, uid, state, notice):
    names = [item["chat_title"] for item in state.get("chat_targets", [])]
    text = notice + "".join(f"\n{i}. {name}" for i, name in enumerate(names, 1))
    payload = {"chat_id": uid, "text": text, "reply_markup": {"inline_keyboard": [
        [{"text": "Back", "callback_data": "addadmin_recipients"}]]}}
    mid = state.get("prompt_id")
    result = tg("editMessageText", dict(payload, message_id=mid)) if mid else tg("sendMessage", payload)
    if result.get("ok"):
        state["prompt_id"] = (result.get("result") or {}).get("message_id") or mid
        if not state.get("destination_keyboard_message_id"):
            opened = destination_picker.open_keyboard(tg, uid, _chat_picker())
            if opened.get("ok"):
                state["destination_keyboard_message_id"] = (opened.get("result") or {}).get("message_id")
            else:
                _send(tg, uid, "Forward a post or send a chat link or ID to select a destination.")
        _state_save(uid, state)
    return result


def _promote_all(uid, tg, state, report_callback=None):
    # Promotion is exclusively performed through the logged-in MTProto account.
    # No Bot API promotion fallback is attempted.
    try:
        from core.mtproto_admin import promote_accounts
    except Exception as exc:
        return ["MTProto promotion module is unavailable: {}".format(str(exc)[:180])]
    targets = list(dict.fromkeys((state.get("user_ids") or []) + (state.get("bot_ids") or [])))
    bot_ids = set(state.get("bot_ids") or [])
    destinations = list(state.get("chat_targets") or [])
    if not destinations and state.get("chat_id"):
        destinations = [{
            "chat_id": state["chat_id"],
            "chat_title": state.get("chat_title") or "Selected chat",
        }]
    results = []
    for destination in destinations:
        title = str(destination.get("chat_title") or destination.get("chat_id") or "Selected chat")
        try:
            report = promote_accounts(
                chat_id=int(destination.get("chat_id") or destination.get("id")),
                target_names=targets,
                bot_names=bot_ids,
                user_refs=state.get("user_refs") or {},
            )
            destination_report = "{}:\n{}".format(
                title, "\n".join(report or ["No promotion results returned."]),
            )
            results.append(destination_report)
            if report_callback:
                report_callback(destination_report)
        except Exception as exc:
            results.append("{}:\nMTProto promotion process stopped: {}".format(
                title, str(exc)[:220],
            ))
    return results or ["No destination chats were selected."]


def _confirm_destinations(tg, uid, state):
    destinations = list(state.get("chat_targets") or [])
    if not destinations and state.get("chat_id"):
        destinations = [{
            "chat_id": int(state["chat_id"]),
            "chat_type": state.get("chat_type") or "chat",
            "chat_title": state.get("chat_title") or "Selected chat",
        }]
    if not destinations:
        _send(
            tg, uid,
            "Select at least one channel or group before confirming.",
            _chat_picker(),
        )
        return True

    if state.get("destination_keyboard_message_id") and not destination_picker.dismiss(tg, uid, state):
        return True
    state["chat_targets"] = destinations
    state["chat_id"] = int(destinations[0].get("chat_id") or destinations[0].get("id"))
    state["chat_type"] = str(destinations[0].get("chat_type") or "chat")
    state["chat_title"] = str(destinations[0].get("chat_title") or "Selected chat")
    state["step"] = "confirm"
    _state_save(uid, state)
    all_ids = (state.get("user_ids") or []) + (state.get("bot_ids") or [])
    names = ", ".join("@" + str(value).lstrip("@") for value in all_ids)
    destination_lines = [
        "{}. {} ({})".format(
            index,
            str(item.get("chat_title") or item.get("chat_id") or "Selected chat"),
            str(item.get("chat_type") or "chat"),
        )
        for index, item in enumerate(destinations, 1)
    ]
    review_text = (
        "Review before promoting:\nDestinations:\n{}\nUsernames: {}\n\n"
        "MTProto will grant the permissions your logged-in account is authorized to delegate.".format(
            "\n".join(destination_lines), names,
        )
    )
    _prompt_send(tg, uid, review_text, {"inline_keyboard": [[
        {"text": "Confirm", "callback_data": "addadmin_confirm"},
        {"text": "Cancel", "callback_data": "addadmin_cancel"},
    ], [{"text": "Back", "callback_data": "addadmin_targets"}]]})
    return True


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    if command == "/add_admin":
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            if cid:
                _send(tg, cid, "Only configured admins can use /add_admin in the bot's private chat.")
            return True
        with _LOCK:
            state = {"step": "recipients"}
            _state_save(uid, state)
        prompt = _prompt_send(
            tg, uid,
            "Send up to 25 Telegram usernames (@username), one per line or separated by commas. "
            "Numeric IDs are not accepted; use public usernames only.",
            {"remove_keyboard": True},
        )
        print(f"ADDADMIN START uid={uid} prompt_ok={bool((prompt or {}).get('ok'))} prompt_error={str((prompt or {}).get('description') or '')[:220]}", flush=True)
        _remove(tg, cid, mid)
        return True

    if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
        return False
    with _LOCK:
        state = _state_get(uid)
        if not state:
            return False
        if command == "/cancel" or text.lower() == "cancel":
            _state_pop(uid)
            _send(tg, uid, "Admin promotion cancelled.", {"remove_keyboard": True})
            _remove(tg, cid, mid)
            return True

        shared_users = msg.get("users_shared") or {}
        if state.get("step") == "users_picker" and shared_users.get("request_id") in {_USERS_REQUEST_ID, _BOTS_REQUEST_ID}:
            request_id = shared_users.get("request_id")
            shared = shared_users.get("users") or [
                {"user_id": value} for value in (shared_users.get("user_ids") or [])
            ]
            seen = set(state.get("user_ids") or []) | set(state.get("bot_ids") or [])
            destination = "bot_ids" if request_id == _BOTS_REQUEST_ID else "user_ids"
            for item in shared:
                if isinstance(item, dict):
                    try:
                        value = int(item.get("user_id") or item.get("id") or 0)
                    except (TypeError, ValueError):
                        value = 0
                    if value and value > 0 and value not in seen and len(seen) < 25:
                        state.setdefault(destination, []).append(value)
                        username = str(item.get("username") or "").strip().lstrip("@")
                        if username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
                            state.setdefault("user_refs", {})[str(value)] = username
                        seen.add(value)
            if not (state.get("user_ids") or state.get("bot_ids")):
                _send(tg, uid, "No accounts were selected. Choose Select Users or Select Bots, or send numeric IDs.", _users_picker())
                return True
            state["step"] = "chat_picker"
            _state_save(uid, state)
            selected_count = len(state.get("user_ids") or []) + len(state.get("bot_ids") or [])
            _prompt_send(
                tg, uid,
                "{} account(s) selected. Select the channel or group where they should become administrators.".format(selected_count),
                _chat_picker(),
            )
            _remove(tg, cid, mid)
            return True

        if state.get("step") == "chat_picker" and _normalize_action_text(text) == "confirm":
            _remove(tg, cid, mid)
            return _confirm_destinations(tg, uid, state)

        if state.get("step") == "recipients":
            try:
                names, unresolved = _parse_recipients(text, tg)
            except ValueError as exc:
                _send(tg, uid, str(exc))
                _remove(tg, cid, mid)
                return True
            if not names:
                _send(tg, uid, "No valid usernames found. Try again.")
                _remove(tg, cid, mid)
                return True
            state["user_ids"] = names
            state["bot_ids"] = []
            state["user_refs"] = {}
            state["unresolved"] = []
            state["step"] = "chat_picker"
            state.setdefault("chat_targets", [])
            _state_save(uid, state)
            prompt = _prompt_send(tg, uid, "Select one or more channels or groups where these usernames should become administrators, then tap Confirm.", _chat_picker())
            print(f"ADDADMIN CHAT PICKER uid={uid} prompt_ok={bool((prompt or {}).get('ok'))} prompt_error={str((prompt or {}).get('description') or '')[:220]}", flush=True)
            _remove(tg, cid, mid)
            return True

        shared_chat = msg.get("chat_shared") or {}
        if state.get("step") == "chat_picker" and not shared_chat:
            from features.destination_picker import selection
            try:
                shared_chat = selection(tg, uid, {"request_ids": {"channel": _CHANNEL_REQUEST_ID, "group": _GROUP_REQUEST_ID}}, msg)
            except ValueError as exc:
                _send(tg, uid, str(exc), _chat_picker())
                return True
        request_id = shared_chat.get("request_id")
        if state.get("step") == "chat_picker" and request_id in {_CHANNEL_REQUEST_ID, _GROUP_REQUEST_ID} and shared_chat.get("chat_id"):
            selected_id = int(shared_chat["chat_id"])
            info = tg("getChat", {"chat_id": selected_id})
            target = (info.get("result") or {}) if info.get("ok") else {}
            expected = "channel" if request_id == _CHANNEL_REQUEST_ID else "group"
            actual = str(target.get("type") or "")
            if info.get("ok") and ((expected == "channel" and actual != "channel") or (
                expected == "group" and actual not in {"group", "supergroup"}
            )):
                _send(tg, uid, "Telegram did not return a valid {}. Please select again.".format(expected), _chat_picker())
                return True
            if info.get("ok") and actual == "group":
                _send(tg, uid, "This is a basic group. Convert it to a supergroup first, then select it again.", _chat_picker())
                return True
            # Bot API getChat may fail when the main bot is not a member. The
            # selected chat is still valid as a locator; MTProto verifies access
            # and administrator rights at execution time.
            selected_type = actual if info.get("ok") else ("channel" if expected == "channel" else "supergroup")
            selected = {
                "chat_id": selected_id,
                "chat_type": selected_type,
                "chat_title": str(target.get("title") or target.get("username") or "Selected chat ({})".format(selected_id)),
            }
            destinations = state.setdefault("chat_targets", [])
            if not any(int(item.get("chat_id") or 0) == selected_id for item in destinations):
                destinations.append(selected)
            _show_targets(tg, uid, state, "Select another channel or group, or tap Confirm to review the selected destinations.")
            _remove(tg, cid, mid)
            return True

        if state.get("step") == "confirm":
            action = _normalize_action_text(text)
            if action in {"cancel", "stop"}:
                _state_pop(uid)
                _send(tg, uid, "Admin promotion cancelled.", {"remove_keyboard": True})
                _remove(tg, cid, mid)
                return True
            if action != "confirm":
                _send(tg, uid, "Tap Confirm or Cancel.")
                _remove(tg, cid, mid)
                return True
            processing = _send(tg, uid, "Processing administrator promotions...")
            print(f"ADDADMIN PROCESSING PROMPT uid={uid} sent={bool((processing or {}).get('ok'))} error={str((processing or {}).get('description') or '')[:220]}", flush=True)
            try:
                print(f"ADDADMIN PROMOTION START uid={uid} users={len(state.get('user_ids') or [])} bots={len(state.get('bot_ids') or [])} destinations={len(state.get('chat_targets') or [])}", flush=True)
                results = _promote_all(uid, tg, state)
            except Exception as exc:
                results = ["Promotion process stopped: {}".format(str(exc)[:220])]
                print(f"ADDADMIN PROMOTION ERROR uid={uid}: {exc}", flush=True)
            _state_pop(uid)
            _send_reports(tg, uid, results)
            print(f"ADDADMIN PROMOTION REPORT uid={uid} destinations={len(results)} delivered separately", flush=True)
            _remove(tg, cid, mid)
            return True
    return False

def handle_callback(cq, tg, is_admin, admin_ids, answer_callback):
    """Handle addadmin review inline-button actions."""
    uid = int((cq.get("from") or {}).get("id") or 0)
    data = str(cq.get("data") or "")
    if data not in {"addadmin_confirm", "addadmin_cancel", "addadmin_targets", "addadmin_recipients"}: return False
    if uid not in admin_ids or not is_admin(uid):
        answer_callback(cq.get("id"), "Not authorized.", True); return True
    with _LOCK:
        state = _state_get(uid)
        message = cq.get("message") or {}
        if state and state.get("prompt_id") and state["prompt_id"] != message.get("message_id"):
            return True
        if data == "addadmin_recipients" and state and state["step"] == "chat_picker":
            destination_picker.dismiss(tg, uid, state)
            mid = state.get("prompt_id")
            _state_save(uid, {"step": "recipients", "prompt_id": mid})
            tg("editMessageText", {"chat_id": uid, "message_id": mid,
                "text": "Send up to 25 Telegram usernames, separated by commas or line breaks.",
                "reply_markup": {"inline_keyboard": []}})
            return True
        if not state or state.get("step") != "confirm" or data == "addadmin_recipients":
            answer_callback(cq.get("id"), "This confirmation has expired.", True); return True
        message = cq.get("message") or {}
        message_chat_id = int((message.get("chat") or {}).get("id") or uid)
        message_id = int(message.get("message_id") or 0)
        if data == "addadmin_targets":
            state["step"] = "chat_picker"
            _show_targets(tg, uid, state, "Choose the channels or groups where these accounts should become administrators.")
            return True
        if data == "addadmin_cancel":
            _state_pop(uid); answer_callback(cq.get("id"), "Cancelled.")
            _send(tg, uid, "Admin promotion cancelled.", {"remove_keyboard": True})
            try: tg("editMessageReplyMarkup", {"chat_id": message_chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})
            except Exception: pass
            return True
        answer_callback(cq.get("id"), "Promotion started.")
        _send(tg, uid, "Processing administrator promotions...")
        try: results = _promote_all(uid, tg, state)
        except Exception as exc: results = ["Promotion process stopped: {}".format(str(exc)[:220])]
        _state_pop(uid)
        _send_reports(tg, uid, results)
        try: tg("editMessageReplyMarkup", {"chat_id": message_chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})
        except Exception: pass
        return True
