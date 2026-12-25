"""Shared Telegram channel/group destination picker used by multi-step workflows."""
import html
import secrets
import re

OPENING = "<i>Select a option below.👇</i>"
INVISIBLE = "\u2063"
LABELS = {True: "Cʜᴀɴɴᴇʟ", False: "Gʀᴏᴜᴘ"}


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


def keyboard(state, *, confirm=True, bot_member=True):
    ids = request_ids(state)
    choices = []
    for kind, request_id in ids.items():
        channel = kind == "channel"
        request = {"request_id": request_id, "chat_is_channel": channel,
                   "request_title": True, "request_username": True,
                   "user_administrator_rights": {"can_manage_chat": True}}
        if bot_member:
            request["bot_is_member"] = True
        choices.append({"text": LABELS[channel], "request_chat": request})
    rows = [choices]
    if confirm:
        rows.append([{"text": "ᴄᴏɴғɪʀᴍ"}])
    return {"keyboard": rows, "resize_keyboard": True, "one_time_keyboard": False, "is_persistent": True}


def open_keyboard(tg, uid, markup):
    return tg("sendMessage", {"chat_id": int(uid), "text": OPENING,
                              "parse_mode": "HTML", "reply_markup": markup})


def dismiss(tg, uid, state=None):
    """Only retry a rejected invisible message, never an uncertain send."""
    payload = {"chat_id": int(uid), "text": INVISIBLE, "reply_markup": {"remove_keyboard": True}}
    result = tg("sendMessage", payload)
    error = str(result.get("description", "")).lower()
    if not result.get("ok") and ("text is empty" in error or "text must be non-empty" in error):
        result = tg("sendMessage", dict(payload, text="..."))
    if not result.get("ok"):
        return False
    helper = (result.get("result") or {}).get("message_id")
    if helper and not result.get("_helper_handled"):
        tg("deleteMessage", {"chat_id": int(uid), "message_id": helper})
    if state is not None:
        anchor = state.pop("destination_keyboard_message_id", None)
        if anchor and anchor != result.get("_retired_picker"):
            tg("deleteMessage", {"chat_id": int(uid), "message_id": anchor})
        for key in ("prompt_ids", "bot_messages"):
            if key in state:
                state[key] = [mid for mid in state[key] if mid != anchor]
    return True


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
    message_id = int(state.get(prompt_id_key) or state.get("progress_message_id") or 0)
    payload = {"chat_id": int(uid), "text": text, "parse_mode": "HTML"}
    if message_id:
        result = tg("editMessageText", dict(payload, message_id=message_id))
        if "message is not modified" in str(result.get("description", "")).lower():
            result = {"ok": True, "result": {"message_id": message_id}}
    else:
        result = tg("sendMessage", payload)
        message_id = int((result.get("result") or {}).get("message_id") or 0)
    if not result.get("ok") or not message_id:
        return result
    state[prompt_id_key] = state["progress_message_id"] = message_id
    if message_id not in tracked:
        tracked.append(message_id)
    if not state.get("destination_keyboard_message_id"):
        opened = open_keyboard(tg, uid, keyboard(state))
        if not opened.get("ok"):
            return opened
        anchor = (opened.get("result") or {}).get("message_id")
        if anchor:
            state["destination_keyboard_message_id"] = anchor
            if anchor not in tracked:
                tracked.append(anchor)
    return result


def chat_reference(text):
    """Resolve public links and internal t.me/c links without following external URLs."""
    value = str(text or "").strip()
    if re.fullmatch(r"-?[0-9]{1,16}", value):
        digits = value.lstrip("-")
        if not int(digits):
            return None
        # A bare ten-digit id may itself begin with 100.
        if value.startswith("-100") or (len(digits) > 10 and digits.startswith("100")):
            return -int(digits)
        if value.startswith("-"):
            return int(value)  # basic group
        return -int("100" + digits)
    match = re.fullmatch(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/"
        r"(?:c/([0-9]{1,13})|(?:s/)?([a-z][a-z0-9_]{3,31}))(?:/[0-9]+){0,2}/?(?:[?#]\S*)?",
        value, re.I)
    if match:
        return -int("100" + match[1]) if match[1] else "@" + match[2]
    if re.fullmatch(r"@[a-zA-Z][a-zA-Z0-9_]{3,31}", value):
        return value
    return None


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
        ref = chat_reference(msg.get("text"))
        if ref is None:
            if re.match(r"(?:https?://)?(?:t\.me|telegram\.me)/", str(msg.get("text", "")), re.I):
                raise ValueError("Use a public chat link, a post link, or the chat ID.")
            return {}
        result = tg("getChat", {"chat_id": ref})
        chat = result.get("result") or {}
        if not result.get("ok") or not chat.get("id") or chat.get("type") not in {"channel", "group", "supergroup"}:
            raise ValueError("Could not verify this channel or group. Check the link or chat ID.")
    chat_type = chat.get("type") or {"channel": "channel", "chat": "group"}.get(origin.get("type"))
    if chat_type not in {"channel", "group", "supergroup"} or not chat.get("id"):
        raise ValueError("Source hidden. Select the chat using the picker.")
    if not can_manage(tg, uid, chat["id"]):
        raise ValueError("Cannot verify Can Manage Chat. Select a chat you manage.")
    kind = "channel" if chat_type == "channel" else "group"
    return dict(chat_id=chat["id"], title=chat.get("title"), request_id=request_ids(state)[kind])
