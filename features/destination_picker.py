"""Shared Telegram channel/group destination picker used by multi-step workflows."""
import html
import secrets


def request_ids(state):
    """Return stable CHANNEL/GROUP request IDs, migrating older state shapes."""
    state = state if isinstance(state, dict) else {}
    current = state.get("destination_request_ids") or state.get("request_ids")
    if isinstance(current, dict) and current.get("channel") and current.get("group"):
        ids = {"channel": int(current["channel"]), "group": int(current["group"])}
    else:
        old = state.get("destination_requests") or {}
        channel = next((int(key) for key, value in old.items() if value == "channel"), 0)
        group = next((int(key) for key, value in old.items() if value == "group"), 0)
        base = int(state.get("request_id") or 0)
        if not channel:
            channel = base or secrets.randbelow(1_700_000_000) + 100_000_000
        if not group:
            group = (base + 1) if base else ((channel + 1) % 2_000_000_000)
        ids = {"channel": channel, "group": group}
    state["destination_request_ids"] = ids
    state["request_ids"] = ids
    state["request_id"] = ids["channel"]
    return ids


def keyboard(state):
    ids = request_ids(state)
    return {
        "keyboard": [
            [
                {"text": "CHANNEL", "request_chat": {
                    "request_id": ids["channel"], "chat_is_channel": True,
                    "bot_is_member": True, "request_title": True, "request_username": True,
                    "user_administrator_rights": {"can_manage_chat": True},
                }},
                {"text": "GROUP", "request_chat": {
                    "request_id": ids["group"], "chat_is_channel": False,
                    "bot_is_member": True, "request_title": True, "request_username": True,
                    "user_administrator_rights": {"can_manage_chat": True},
                }},
            ],
            [{"text": "CONFIRM"}],
        ],
        "resize_keyboard": True,
        "one_time_keyboard": False,
        "is_persistent": True,
    }


def selected_kind(state, request_id):
    ids = request_ids(state)
    try:
        value = int(request_id)
    except (TypeError, ValueError):
        return None
    if value == ids["channel"]:
        return "channel"
    if value == ids["group"]:
        return "group"
    return None


def prompt_text(notice, destinations):
    lines = [
        "<b><u>🎯 DESTINATION SELECTION</u></b>",
        "",
        "<i>" + html.escape(str(notice or "Select CHANNEL or GROUP destinations, then tap CONFIRM.")) + "</i>",
    ]
    names = []
    for item in destinations or []:
        if isinstance(item, dict):
            name = item.get("title") or item.get("name") or "Destination"
        else:
            name = item
        names.append(str(name))
    if names:
        lines.extend(["", "<b>Added Destinations:</b>"])
        lines.extend("<i>{}. {}</i>".format(index, html.escape(name)) for index, name in enumerate(names, 1))
    return "\n".join(lines)


def show(tg, uid, state, notice=None, destinations=None, prompt_id_key="destination_prompt_id", tracked_ids_key="bot_messages"):
    """Keep editable text panel separate from the ReplyKeyboard anchor message."""
    text = prompt_text(notice, destinations)
    tracked = state.setdefault(tracked_ids_key, [])
    message_id = int(state.get(prompt_id_key) or 0)
    if message_id:
        result = tg("editMessageText", {"chat_id": int(uid), "message_id": message_id, "text": text, "parse_mode": "HTML"})
        description = str(result.get("description") or "").lower()
        if result.get("ok") or "message is not modified" in description:
            state["progress_message_id"] = message_id
            panel_result = result if result.get("ok") else {"ok": True, "result": {"message_id": message_id}}
        else:
            print(f"DESTINATION PANEL EDIT FAILED uid={uid} message_id={message_id}: {result.get('description') or result}", flush=True)
            try:
                tg("deleteMessage", {"chat_id": int(uid), "message_id": message_id})
            except Exception as delete_exc:
                print(f"DESTINATION PANEL STALE DELETE ERROR uid={uid} message_id={message_id}: {delete_exc}", flush=True)
            state.pop(prompt_id_key, None)
            if state.get("progress_message_id") == message_id:
                state.pop("progress_message_id", None)
            state[tracked_ids_key] = [int(mid) for mid in tracked if int(mid or 0) != message_id]
            message_id = 0
            panel_result = None
    else:
        panel_result = None
    if not message_id:
        result = tg("sendMessage", {"chat_id": int(uid), "text": text, "parse_mode": "HTML"})
        if result.get("ok"):
            message_id = int((result.get("result") or {}).get("message_id") or 0)
            if message_id:
                state[prompt_id_key] = message_id
                state["progress_message_id"] = message_id
                tracked = state.setdefault(tracked_ids_key, [])
                if message_id not in tracked:
                    tracked.append(message_id)
                panel_result = result
        else:
            print(f"DESTINATION PANEL SEND FAILED uid={uid}: {result}", flush=True)
            panel_result = result
    if not int(state.get("destination_keyboard_message_id") or 0):
        keyboard_result = tg("sendMessage", {"chat_id": int(uid), "text": "<i>Select Option Below.👇</i>", "parse_mode": "HTML", "reply_markup": keyboard(state)})
        if keyboard_result.get("ok"):
            keyboard_mid = int((keyboard_result.get("result") or {}).get("message_id") or 0)
            if keyboard_mid:
                state["destination_keyboard_message_id"] = keyboard_mid
                tracked = state.setdefault(tracked_ids_key, [])
                if keyboard_mid not in tracked:
                    tracked.append(keyboard_mid)
        else:
            print(f"DESTINATION KEYBOARD SEND FAILED uid={uid}: {keyboard_result}", flush=True)
    return panel_result or {"ok": True, "result": {"message_id": message_id}}


def can_manage(tg, uid, chat_id):
    response = tg("getChatMember", {"chat_id": int(chat_id), "user_id": int(uid)})
    member = response.get("result") or {}
    return response.get("ok") and (member.get("status") == "creator" or
        (member.get("status") == "administrator" and member.get("can_manage_chat") is True))


def selection(tg, uid, state, msg):
    # Native service messages are filtered by Telegram. A forward has no such guarantee.
    if msg.get("chat_shared"):
        return msg["chat_shared"]
    origin = msg.get("forward_origin") or {}
    chat = origin.get("chat") or origin.get("sender_chat") or msg.get("forward_from_chat") or {}
    if not chat and not origin and not msg.get("forward_from_chat"):
        return {}
    chat_type = chat.get("type") or {"channel": "channel", "chat": "group"}.get(origin.get("type"))
    if chat_type not in {"channel", "group", "supergroup"} or not chat.get("id"):
        raise ValueError("Source hidden. Select the chat using the picker.")
    if not can_manage(tg, uid, chat["id"]):
        raise ValueError("Cannot verify Can Manage Chat. Select a chat you manage.")
    kind = "channel" if chat_type == "channel" else "group"
    return dict(chat_id=chat["id"], title=chat.get("title"), request_id=request_ids(state)[kind])
