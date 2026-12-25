"""One-post /ongoing publisher with persistent destinations and a replaceable link button."""
import copy
from features import ongoing_format
import html
import re
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit

from features import destination_picker as _destination_picker


_LOCK = threading.RLock()
_STATES = {}
_SETTINGS_COLLECTION = None
_SOURCE_MARKUP_LOOKUP = None
_MAX_DESTINATIONS = 10
_VALID_BUTTON_STYLES = {"primary", "success", "danger"}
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


def set_settings_collection(collection):
    """Inject the durable MongoDB collection owned by the main bot."""
    global _SETTINGS_COLLECTION
    _SETTINGS_COLLECTION = collection


def set_source_markup_lookup(callback):
    """Inject the main bot's persisted source-keyboard lookup."""
    global _SOURCE_MARKUP_LOOKUP
    _SOURCE_MARKUP_LOOKUP = callback if callable(callback) else None


def _small_caps(value):
    return re.sub(
        r"[A-Za-z]+",
        lambda match: match.group(0).translate(_SMALL_CAPS),
        str(value or ""),
    )


def _collection():
    return _SETTINGS_COLLECTION


def _clean_destinations(items):
    result = []
    seen = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            chat_id = int(item.get("id") or item.get("chat_id") or 0)
        except (TypeError, ValueError):
            continue
        if not chat_id or chat_id in seen:
            continue
        seen.add(chat_id)
        title = str(item.get("title") or item.get("name") or chat_id).strip()
        result.append({"id": chat_id, "title": title[:160] or str(chat_id)})
        if len(result) >= _MAX_DESTINATIONS:
            break
    return result


def _clean_button(button):
    if not isinstance(button, dict):
        return None
    label = str(button.get("text") or "")
    if not label.strip() or len(label) > 64:
        return None
    result = {"text": label}
    style = str(button.get("style") or "").strip().lower()
    if style in _VALID_BUTTON_STYLES:
        result["style"] = style
    return result


def _clean_template(value):
    if not isinstance(value, dict):
        return None
    text = value.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 4096:
        return None
    return {"text": text, "entities": copy.deepcopy(value.get("entities") or [])}


def _load_settings(uid):
    collection = _collection()
    if collection is None:
        return None
    try:
        record = collection.find_one({"_id": "ongoing:shared"}) or {}
        destinations = _clean_destinations(record.get("destinations") or [])
        button = _clean_button(record.get("button"))
        # Import all legacy owner records once, even if an empty shared record exists.
        if not record.get("legacy_migrated"):
            finder = getattr(collection, "find", None)
            if callable(finder):
                legacy_records = [item for item in finder({"_id": {"$regex": "^ongoing:"}}) if isinstance(item, dict) and item.get("_id") != "ongoing:shared"]
            else:
                legacy = collection.find_one({"_id": "ongoing:{}".format(int(uid))})
                legacy_records = [legacy] if legacy else []
            def score(item):
                return (int(bool(_clean_destinations(item.get("destinations") or []))) + int(bool(_clean_button(item.get("button")))), str(item.get("updated_at") or ""))
            legacy_records.sort(key=score, reverse=True)
            for legacy in legacy_records:
                if not destinations:
                    destinations = _clean_destinations(legacy.get("destinations") or [])
                if not button:
                    button = _clean_button(legacy.get("button"))
                if destinations and button:
                    break
            collection.update_one({"_id": "ongoing:shared"}, {"$set": {"uid": int(uid), "destinations": destinations, "button": button, "legacy_migrated": True, "updated_at": datetime.now(timezone.utc)}}, upsert=True)
        result = {"destinations": destinations, "button": button}
        template = _clean_template(record.get("template"))
        if template:
            result["template"] = template
        return result
    except Exception as exc:
        print("ONGOING SETTINGS LOAD ERROR uid={}: {}".format(uid, exc), flush=True)
        return None
def _save_settings(uid, settings):
    collection = _collection()
    if collection is None:
        return False
    payload = {
        "uid": int(uid),
        "destinations": _clean_destinations(settings.get("destinations") or []),
        "button": _clean_button(settings.get("button")),
        "template": _clean_template(settings.get("template")),
        "legacy_migrated": True,
        "updated_at": datetime.now(timezone.utc),
    }
    try:
        collection.update_one(
            {"_id": "ongoing:shared"},
            {"$set": payload},
            upsert=True,
        )
        return True
    except Exception as exc:
        print("ONGOING SETTINGS SAVE ERROR uid={}: {}".format(uid, exc), flush=True)
        return False


def _is_admin(uid, is_admin, admin_ids):
    try:
        if callable(is_admin) and is_admin(int(uid)):
            return True
    except Exception:
        pass
    try:
        return int(uid) in set(int(value) for value in (admin_ids or set()))
    except Exception:
        return False


def _is_private(msg):
    return str((msg.get("chat") or {}).get("type") or "") == "private"


def _panel_text(title, lines=()):
    safe_title = html.escape(str(title or "ONGOING"))
    output = ["<b><u>{}</u></b>".format(safe_title), ""]
    output.extend("<i>{}</i>".format(html.escape(str(line or ""))) for line in lines)
    return "\n".join(output)


def _track_message(state, result, key=None):
    if not isinstance(result, dict) or not result.get("ok"):
        return 0
    message_id = int((result.get("result") or {}).get("message_id") or 0)
    if message_id:
        if key:
            state[key] = message_id
        tracked = state.setdefault("bot_messages", [])
        if message_id not in tracked:
            tracked.append(message_id)
    return message_id


def _edit_or_send_panel(tg, uid, state, text, inline_keyboard=None):
    payload = {
        "chat_id": int(uid),
        "text": str(text),
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": inline_keyboard or []},
    }
    current_id = int(state.get("destination_prompt_id") or 0)
    if current_id:
        result = tg("editMessageText", dict(payload, message_id=current_id))
        description = str(result.get("description") or "").lower()
        if result.get("ok") or "message is not modified" in description:
            state["progress_message_id"] = current_id
            return result if result.get("ok") else {"ok": True, "result": {"message_id": current_id}}
        print(
            "ONGOING PANEL EDIT FAILED uid={} message_id={}: {}".format(uid, current_id, result),
            flush=True,
        )
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": current_id})
        except Exception as exc:
            print("ONGOING STALE PANEL DELETE ERROR uid={}: {}".format(uid, exc), flush=True)
        state["bot_messages"] = [
            int(value) for value in state.get("bot_messages") or []
            if int(value or 0) != current_id
        ]
        state.pop("destination_prompt_id", None)
        state.pop("progress_message_id", None)

    result = tg("sendMessage", payload)
    message_id = _track_message(state, result, "destination_prompt_id")
    if message_id:
        state["progress_message_id"] = message_id
    elif not result.get("ok"):
        print("ONGOING PANEL SEND FAILED uid={}: {}".format(uid, result), flush=True)
    return result


def _render_home(tg, uid, state, settings):
    destinations = settings.get("destinations") or []
    button = settings.get("button") or {}
    destination_status = "Destinations: {}".format(len(destinations))
    button_status = "Button: {}".format(button.get("text") or "Not configured")
    rows = [
        [{
            "text": _small_caps("Destination"),
            "callback_data": "ongoing:destination",
            "style": "primary",
        }],
        [{
            "text": _small_caps("Button"),
            "callback_data": "ongoing:button",
            "style": "success",
        }],
    ]
    rows.append([{"text": _small_caps("Caption Format"), "callback_data": "ongoing:template"}])
    rows.append([{"text": _small_caps("Back"), "callback_data": "settings"}])
    state.update({"flow": "config", "step": "home"})
    return _edit_or_send_panel(
        tg, uid, state,
        _panel_text("ONGOING SETTINGS", [destination_status, button_status,
                    "Caption Format: " + ("Configured" if settings.get("template") else "Off"),
                    *[str(item["id"]) for item in destinations]]),
        rows,
    )


def _render_destinations(tg, uid, state, settings, notice=None):
    destinations = settings.get("destinations") or []
    lines = []
    if notice:
        lines.append(notice)
        lines.append("")
    if destinations:
        lines.extend(
            "{}. {}".format(index, item.get("title") or item.get("id"))
            for index, item in enumerate(destinations, 1)
        )
    else:
        lines.append("No destinations selected yet.")
    lines.append("Select ADD DESTINATION to choose channels or groups.")
    rows = []
    for item in destinations:
        chat_id = int(item.get("id") or 0)
        title = str(item.get("title") or chat_id)
        rows.append([{
            "text": _small_caps("Remove " + title[:28]),
            "callback_data": "ongoing:dest:remove:{}".format(chat_id),
            "style": "danger",
        }])
    rows.append([{
        "text": _small_caps("Add Destination"),
        "callback_data": "ongoing:dest:add",
        "style": "success",
    }])
    rows.append([{
        "text": _small_caps("Done"),
        "callback_data": "ongoing:dest:done",
        "style": "primary",
    }])
    state.update({"flow": "config", "step": "destinations"})
    return _edit_or_send_panel(
        tg, uid, state,
        _panel_text("ONGOING DESTINATIONS", lines),
        rows,
    )


def _dismiss_reply_keyboard(tg, uid, state):
    anchor_id = int(state.get("destination_keyboard_message_id") or 0)
    if not anchor_id:
        return
    try:
        result = tg("sendMessage", {
            "chat_id": int(uid),
            "text": "<i>Destination selector closed.</i>",
            "parse_mode": "HTML",
            "reply_markup": {"remove_keyboard": True},
        })
        helper_id = int((result.get("result") or {}).get("message_id") or 0) if result.get("ok") else 0
        if helper_id:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": helper_id})
    except Exception as exc:
        print("ONGOING REPLY KEYBOARD DISMISS ERROR uid={}: {}".format(uid, exc), flush=True)
    if anchor_id:
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": anchor_id})
        except Exception as exc:
            print("ONGOING PICKER ANCHOR DELETE ERROR uid={}: {}".format(uid, exc), flush=True)
    state["bot_messages"] = [
        int(value) for value in state.get("bot_messages") or []
        if int(value or 0) != anchor_id
    ]
    state.pop("destination_keyboard_message_id", None)


def _delete_user_message(tg, uid, message_id):
    try:
        message_id = int(message_id or 0)
    except (TypeError, ValueError):
        return False
    if not message_id:
        return False
    try:
        result = tg("deleteMessage", {"chat_id": int(uid), "message_id": message_id})
        return bool(result.get("ok"))
    except Exception as exc:
        print("ONGOING USER INPUT CLEANUP ERROR uid={} mid={}: {}".format(uid, message_id, exc), flush=True)
        return False


def _cleanup(tg, uid, state, dismiss_keyboard=True, delete_user_inputs=False):
    if dismiss_keyboard and state.get("destination_keyboard_message_id"):
        _dismiss_reply_keyboard(tg, uid, state)
    if delete_user_inputs:
        for message_id in state.get("user_input_message_ids") or []:
            _delete_user_message(tg, uid, message_id)
    ids = set()
    for value in state.get("bot_messages") or []:
        try:
            ids.add(int(value))
        except (TypeError, ValueError):
            continue
    for key in (
        "destination_prompt_id",
        "destination_keyboard_message_id",
        "progress_message_id",
    ):
        try:
            value = int(state.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value:
            ids.add(value)
    for message_id in sorted(ids):
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": message_id})
        except Exception as exc:
            print("ONGOING MESSAGE CLEANUP ERROR uid={} mid={}: {}".format(uid, message_id, exc), flush=True)
    state.clear()


def _forward_source_ids(msg):
    origin = msg.get("forward_origin") or {}
    if isinstance(origin, dict):
        kind = str(origin.get("type") or "")
        if kind == "channel":
            chat = origin.get("chat") or {}
            try:
                return int(chat.get("id") or 0), int(origin.get("message_id") or 0)
            except (TypeError, ValueError):
                return 0, 0
        if kind == "chat":
            chat = origin.get("sender_chat") or {}
            try:
                return int(chat.get("id") or 0), int(origin.get("message_id") or 0)
            except (TypeError, ValueError):
                return 0, 0
    chat = msg.get("forward_from_chat") or {}
    try:
        return int(chat.get("id") or 0), int(msg.get("forward_from_message_id") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _source_markup(msg):
    markup = msg.get("reply_markup")
    if isinstance(markup, dict) and markup.get("inline_keyboard"):
        return markup
    chat_id, message_id = _forward_source_ids(msg)
    lookup = _SOURCE_MARKUP_LOOKUP
    if chat_id and message_id and callable(lookup):
        try:
            recovered = lookup(chat_id, message_id)
            if isinstance(recovered, dict) and recovered.get("inline_keyboard"):
                return recovered
        except Exception as exc:
            print(
                "ONGOING SOURCE BUTTON LOOKUP ERROR chat={} message={}: {}".format(
                    chat_id, message_id, exc
                ),
                flush=True,
            )
    return None


def _button_from_message(msg):
    markup = _source_markup(msg)
    keyboard = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    buttons = []
    if isinstance(keyboard, list):
        for row in keyboard:
            if not isinstance(row, list):
                continue
            buttons.extend(button for button in row if isinstance(button, dict))
    if len(buttons) != 1:
        return None, "Send a post containing exactly one inline button."
    button = buttons[0]
    label = str(button.get("text") or "")
    if len(label) > 64:
        return None, "The inline button label must be 64 characters or fewer."
    saved = _clean_button(button)
    if saved is None:
        return None, "The inline button must have a visible label."
    return saved, ""


def _valid_button_url(value, msg=None):
    candidates = []
    if isinstance(msg, dict):
        for entity_field in ("entities", "caption_entities"):
            for entity in msg.get(entity_field) or []:
                if isinstance(entity, dict) and entity.get("type") == "text_link" and entity.get("url"):
                    candidates.append(str(entity.get("url")).strip())
    raw = str(value or "").strip()
    if raw:
        candidates.append(raw)

    for candidate in candidates:
        if not candidate:
            continue
        if re.match(r"^(?:t\.me|telegram\.me)/", candidate, re.I):
            candidate = "https://" + candidate
        elif "://" not in candidate:
            candidate = "https://" + candidate
        if re.search(r"\s", candidate):
            continue
        parsed = urlsplit(candidate)
        scheme = parsed.scheme.lower()
        if scheme in {"http", "https"} and parsed.netloc:
            return candidate
        if scheme == "tg" and (parsed.netloc or parsed.path):
            return candidate
    return None

def _validate_destination(tg, chat_id):
    info = tg("getChat", {"chat_id": int(chat_id)})
    if not info.get("ok"):
        return False, str(info.get("description") or "Telegram could not access this destination."), {}
    chat = info.get("result") or {}
    if str(chat.get("type") or "") not in {"channel", "group", "supergroup"}:
        return False, "Select a channel or group.", chat

    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0)) if me.get("ok") else 0
    if not bot_id:
        return False, "Telegram could not verify the bot account.", chat
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this destination."), chat
    member_data = member.get("result") or {}
    status = str(member_data.get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in the destination.", chat
    if str(chat.get("type") or "") == "channel" and status != "creator":
        if member_data.get("can_post_messages") is False:
            return False, "Bot needs Post Messages permission in this channel.", chat
    return True, "", chat


def _render_picker_prompt(tg, uid, state, settings, notice):
    lines = [str(notice or "Select CHANNEL or GROUP destinations, then tap CONFIRM.")]
    destinations = settings.get("destinations") or []
    if destinations:
        lines.append("")
        lines.extend(
            "{}. {}".format(index, item.get("title") or item.get("id"))
            for index, item in enumerate(destinations, 1)
        )
    return _edit_or_send_panel(
        tg, uid, state,
        _panel_text("ONGOING DESTINATIONS", lines),
        [],
    )


def _show_picker(tg, uid, state, settings):
    state.update({"flow": "config", "step": "destination"})
    state.pop("destination_keyboard_message_id", None)
    _destination_picker.request_ids(state)
    # Keep the shared /copy request_chat schema, while styling only this
    # feature's keyboard labels in Small Caps.
    result = _render_picker_prompt(
        tg, uid, state, settings,
        "Select CHANNEL or GROUP below, then tap CONFIRM.",
    )
    reply_keyboard = copy.deepcopy(_destination_picker.keyboard(state))
    for row in reply_keyboard.get("keyboard") or []:
        for button in row or []:
            if isinstance(button, dict) and button.get("text"):
                button["text"] = _small_caps(button["text"])
    anchor = tg("sendMessage", {
        "chat_id": int(uid),
        "text": "<i>Select Option Below.👇</i>",
        "parse_mode": "HTML",
        "reply_markup": reply_keyboard,
    })
    _track_message(state, anchor, "destination_keyboard_message_id")
    return result


def _send_html_message(tg, uid, text):
    return tg("sendMessage", {
        "chat_id": int(uid),
        "text": "<i>{}</i>".format(html.escape(str(text or ""))),
        "parse_mode": "HTML",
    })


def _render_prompt(tg, uid, state, text):
    return _edit_or_send_panel(
        tg, uid, state,
        "<i>{}</i>".format(html.escape(str(text or ""))),
        [],
    )


def open_settings(tg, uid, mid=None):
    settings = _load_settings(uid)
    if settings is None:
        return _send_html_message(tg, uid, "Ongoing settings storage is unavailable. Check MongoDB.")
    state = {"flow": "config", "step": "home", "bot_messages": [], "destination_prompt_id": mid}
    with _LOCK:
        _STATES[uid] = state
    return _render_home(tg, uid, state, settings)


def _start_publish(tg, uid):
    settings = _load_settings(uid)
    if settings is None:
        _send_html_message(tg, uid, "Ongoing settings storage is unavailable. Check the MongoDB connection, then retry /ongoing.")
        return True
    if not settings.get("destinations") or not settings.get("button"):
        open_settings(tg, uid)
        return True
    state = {
        "flow": "publish",
        "step": "message",
        "destinations": copy.deepcopy(settings["destinations"]),
        "button": copy.deepcopy(settings["button"]),
        "template": copy.deepcopy(settings.get("template")),
        "bot_messages": [],
        "user_input_message_ids": [],
    }
    with _LOCK:
        _STATES[int(uid)] = state
    _render_prompt(tg, uid, state, "Send the post or its link first. Then send the other item.")
    return True


def _finish_publish(tg, uid, state, link):
    source_chat_id = int(state.get("source_chat_id") or 0)
    source_message_id = int(state.get("source_message_id") or 0)
    destinations = _clean_destinations(state.get("retry_destinations") or state.get("destinations") or [])
    button = _clean_button(state.get("button"))
    if not source_chat_id or not source_message_id or not button:
        _send_html_message(tg, uid, "The saved post or button settings are incomplete. Start /ongoing again.")
        _cleanup(tg, uid, state)
        with _LOCK:
            _STATES.pop(int(uid), None)
        return True

    inline_button = {
        "text": button["text"],
        "url": link,
        # The main bot strips this internal marker before Telegram's API call;
        # it prevents the global UI formatter from changing the saved label.
        "_preserve_button_content": True,
    }
    if button.get("style") in _VALID_BUTTON_STYLES:
        inline_button["style"] = button["style"]
    reply_markup = {"inline_keyboard": [[inline_button]]}
    successes = []
    failures = []
    remaining = []
    for destination in destinations:
        chat_id = int(destination.get("id") or 0)
        title = str(destination.get("title") or chat_id)
        try:
            result = tg("copyMessage", {
                "chat_id": chat_id,
                "from_chat_id": source_chat_id,
                "message_id": source_message_id,
                "reply_markup": copy.deepcopy(reply_markup),
                **copy.deepcopy(state.get("rendered_caption") or {}),
            })
            if result.get("ok"):
                successes.append(title)
            else:
                description = str(result.get("description") or "Telegram rejected the copy.")
                remaining.append(destination)
                failures.append((title, description[:180]))
                print(
                    "ONGOING COPY FAILED uid={} source={}:{} destination={}: {}".format(
                        uid, source_chat_id, source_message_id, chat_id, result
                    ),
                    flush=True,
                )
        except Exception as exc:
            remaining.append(destination)
            failures.append((title, str(exc)[:180]))
            print(
                "ONGOING COPY EXCEPTION uid={} source={}:{} destination={}: {}".format(
                    uid, source_chat_id, source_message_id, chat_id, exc
                ),
                flush=True,
            )

    summary = "Delivered to {}/{} destinations.".format(len(successes), len(destinations))
    if failures:
        summary += "\nFailed:"
        summary += "\n" + "\n".join("{}: {}".format(name, error) for name, error in failures[:5])
    if remaining:
        summary += "\nThe source post is available for retry."
    else:
        summary = "✨ " + summary
    _send_html_message(tg, uid, summary)

    if successes and not remaining:
        state.pop("retry_destinations", None)
        # Keep /ongoing active for the next post + link pair. Only the inputs
        # from this completed delivery are removed; the reusable prompt stays.
        for message_id in state.get("user_input_message_ids") or []:
            _delete_user_message(tg, uid, message_id)
        state["user_input_message_ids"] = []
        state.pop("source_chat_id", None)
        state.pop("source_message_id", None)
        state.pop("rendered_caption", None)
        state.pop("pending_link", None)
        state["step"] = "message"
        _render_prompt(
            tg, uid, state,
            "Send the next post or its link first. Use /cancel to stop.",
        )
    else:
        # Keep the post and session available so the user can retry with
        # another link without having to submit the post again.
        state["retry_destinations"] = remaining
        state["step"] = "link"
        _render_prompt(
            tg, uid, state,
            "Check the failed destinations. Send a link to retry only those chats, or use /cancel to stop.",
        )
    return True


def _format_prompt(tg, uid, state, error=""):
    lines = ["<u><b>CAPTION FORMAT</b></u>", ""]
    if error:
        lines.extend([html.escape(error), ""])
    lines.extend(["Tap a variable or use its Copy button. Paste it wherever its value should appear.", ""])
    for key, description in ongoing_format.VARIABLES.items():
        lines.append("<code>{ong_" + key + "}</code> — " + html.escape(description))
    lines.extend(["", "Send the full caption in one message to save it. Apply bold, italics or quotes to the variables as needed.",
                  "Missing values are skipped. Remove the format to use the original caption."])
    buttons = [{"text": _small_caps("Copy " + key), "copy_text": {"text": "{ong_" + key + "}"}}
               for key in ongoing_format.KEYS]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return _edit_or_send_panel(tg, uid, state, "\n".join(lines), rows + [
        [{"text": _small_caps("Remove format"), "callback_data": "ongoing:template:remove", "style": "danger"}],
        [{"text": _small_caps("Back"), "callback_data": "ongoing:home"}],
    ])


def _handle_config_message(msg, tg, uid, state):
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    mid = int(msg.get("message_id") or 0)
    settings = _load_settings(uid)
    if settings is None:
        _send_html_message(tg, uid, "Ongoing settings storage is unavailable. Check the MongoDB connection.")
        return True

    if state.get("step") == "template":
        template = _clean_template({"text": msg.get("text"), "entities": msg.get("entities")})
        if command or not template or len(template["text"]) > 1024:
            _format_prompt(tg, uid, state, "Send formatted text up to 1024 characters.")
            return True
        try:
            ongoing_format.validate(template["text"])
        except ValueError:
            _format_prompt(tg, uid, state, "Unknown variable. Use the names below.")
            return True
        settings["template"] = template
        if not _save_settings(uid, settings):
            _send_html_message(tg, uid, "Format could not be saved.")
            return True
        _delete_user_message(tg, uid, mid)
        _render_home(tg, uid, state, settings)
        return True

    if state.get("step") == "button":
        if command:
            if command == "/cancel":
                return _cancel(tg, uid, state, msg)
            _render_prompt(tg, uid, state, "Send one post containing exactly one inline button, or use /cancel.")
            return True
        button, error = _button_from_message(msg)
        if not button:
            _render_prompt(tg, uid, state, error)
            return True
        settings["button"] = button
        if not _save_settings(uid, settings):
            _send_html_message(tg, uid, "The button could not be saved. Your previous button setting is unchanged.")
            return True
        if mid:
            _delete_user_message(tg, uid, mid)
        _render_home(tg, uid, state, settings)
        return True

    if state.get("step") == "destination":
        try:
            shared = _destination_picker.selection(tg, uid, state, msg)
        except ValueError as exc:
            tg("sendMessage", {"chat_id": uid, "text": str(exc)})
            return True
        shared_chat_id = shared.get("chat_id")
        normalized = text.casefold().strip()
        if normalized in {"confirm", "done"}:
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
                except Exception:
                    pass
            _dismiss_reply_keyboard(tg, uid, state)
            settings = _load_settings(uid)
            if settings is not None:
                _render_destinations(tg, uid, state, settings, "Destination selection saved.")
            return True
        if normalized in {"cancel", "back"}:
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
                except Exception:
                    pass
            _dismiss_reply_keyboard(tg, uid, state)
            _render_destinations(tg, uid, state, settings)
            return True
        if shared_chat_id is None:
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
                except Exception:
                    pass
            return True

        try:
            selected_id = int(shared_chat_id)
        except (TypeError, ValueError):
            _send_html_message(tg, uid, "Telegram returned an invalid destination. Select it again.")
            return True
        existing = settings.get("destinations") or []
        if any(int(item.get("id") or 0) == selected_id for item in existing):
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
                except Exception:
                    pass
            _render_picker_prompt(
                tg, uid, state, settings,
                "Destination already added. Select another or tap CONFIRM.",
            )
            return True
        if len(existing) >= _MAX_DESTINATIONS:
            _send_html_message(tg, uid, "You can select up to {} destinations.".format(_MAX_DESTINATIONS))
            return True
        ok, error, chat = _validate_destination(tg, selected_id)
        if not ok:
            if mid:
                try:
                    tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
                except Exception:
                    pass
            _render_picker_prompt(
                tg, uid, state, settings,
                "Destination permission failed: {} Select another channel or group.".format(error),
            )
            return True
        title = str(shared.get("title") or shared.get("username") or chat.get("title") or chat.get("username") or selected_id)
        settings["destinations"] = _clean_destinations(existing + [{"id": selected_id, "title": title}])
        if not _save_settings(uid, settings):
            _send_html_message(tg, uid, "The destination could not be saved. Check the MongoDB connection.")
            return True
        if mid:
            try:
                tg("deleteMessage", {"chat_id": int(uid), "message_id": mid})
            except Exception:
                pass
        _render_picker_prompt(
            tg, uid, state, settings,
            "Added {}. Select more destinations or tap CONFIRM. ({}/{})".format(
                title, len(settings["destinations"]), _MAX_DESTINATIONS
            ),
        )
        return True

    return False


def _cancel(tg, uid, state, msg=None):
    if msg and msg.get("message_id"):
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": int(msg["message_id"])})
        except Exception:
            pass
    _cleanup(tg, uid, state)
    with _LOCK:
        _STATES.pop(int(uid), None)
    if not (msg or {}).get("superseding_workflow"):
        _send_html_message(tg, uid, "Ongoing was cancelled.")
    return True


def handle_message(msg, tg, is_admin, admin_ids):
    """Handle /ongoing, /ong_settings, and their private multi-step conversations."""
    if not isinstance(msg, dict) or not _is_private(msg):
        return False
    uid = int((msg.get("from") or {}).get("id") or 0)
    if not uid:
        return False
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    authorized = _is_admin(uid, is_admin, admin_ids)

    with _LOCK:
        state = _STATES.get(uid)

    if command in {"/ongoing", "/ong_settings"}:
        if not authorized:
            _send_html_message(tg, uid, "This command is available to bot administrators only.")
            return True
        if command == "/ongoing":
            return _start_publish(tg, uid)
        _delete_user_message(tg, uid, msg.get("message_id"))
        open_settings(tg, uid)
        return True

    if state is None:
        return False
    if not authorized:
        with _LOCK:
            _STATES.pop(uid, None)
        return False

    if command == "/cancel":
        return _cancel(tg, uid, state, msg)

    if state.get("flow") == "config":
        return _handle_config_message(msg, tg, uid, state)

    if state.get("flow") != "publish":
        return False

    mid = int(msg.get("message_id") or 0)
    cid = int((msg.get("chat") or {}).get("id") or 0)
    if state.get("step") == "message":
        if command:
            _send_html_message(tg, uid, "Send the post first, or use /cancel to stop.")
            return True
        if mid <= 0:
            return True
        # Only a standalone explicit URL, not a forwarded text post or caption,
        # can be the link-first input. Do not use the permissive button parser
        # to classify arbitrary single words as URLs.
        standalone = bool(re.fullmatch(r"(?:https?://|tg://|(?:t\.me|telegram\.me)/)\S+", text, re.I))
        if (standalone and not state.get("pending_link") and not msg.get("forward_origin")
                and not msg.get("forward_from_chat") and not msg.get("forward_date") and not msg.get("photo")):
            link = _valid_button_url(text, msg)
            if link:
                state["pending_link"] = link
                state.setdefault("user_input_message_ids", []).append(mid)
                _render_prompt(tg, uid, state, "Link saved. Now send the post.")
                return True
        if state.get("template") and not msg.get("photo"):
            _render_prompt(tg, uid, state, "Caption Format is enabled. Send a single photo post with its caption.")
            return True
        if state.get("template"):
            try:
                state["rendered_caption"] = ongoing_format.render(state["template"], msg)
            except ValueError as exc:
                _render_prompt(tg, uid, state, str(exc))
                return True
        state["source_chat_id"] = cid
        state["source_message_id"] = mid
        state.setdefault("user_input_message_ids", []).append(mid)
        state["step"] = "link"
        if state.get("pending_link"):
            return _finish_publish(tg, uid, state, state["pending_link"])
        _render_prompt(tg, uid, state, "Now send the link for the button. This link will replace the previous post's button URL.")
        return True

    if state.get("step") == "link":
        link = _valid_button_url(text or msg.get("caption"), msg)
        if not link:
            _render_prompt(tg, uid, state, "Send a valid HTTP, HTTPS, t.me, or tg:// link.")
            return True
        if mid:
            state.setdefault("user_input_message_ids", []).append(mid)
        return _finish_publish(tg, uid, state, link)

    return False


def _restore_config_state(uid):
    with _LOCK:
        state = _STATES.get(int(uid))
        if state is None:
            state = {"flow": "config", "step": "home", "bot_messages": []}
            _STATES[int(uid)] = state
        return state


def handle_callback(cq, tg, is_admin, admin_ids, answer=None):
    """Handle the inline settings panels for /ong_settings."""
    data = str(cq.get("data") or "")
    if not data.startswith("ongoing:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    if str((message.get("chat") or {}).get("type") or "") != "private" or not _is_admin(uid, is_admin, admin_ids):
        if callable(answer):
            answer(cq.get("id"), "Not authorized.", True)
        return True

    settings = _load_settings(uid)
    if settings is None:
        if callable(answer):
            answer(cq.get("id"), "Settings storage unavailable.", True)
        return True
    state = _restore_config_state(uid)
    if callable(answer):
        answer(cq.get("id"), "Updated.")

    if data == "ongoing:home":
        _dismiss_reply_keyboard(tg, uid, state)
        _render_home(tg, uid, state, settings)
        return True
    if data == "ongoing:destination":
        _dismiss_reply_keyboard(tg, uid, state)
        _render_destinations(tg, uid, state, settings)
        return True
    if data in {"ongoing:template", "ongoing:header"}:
        _dismiss_reply_keyboard(tg, uid, state)
        state.update({"flow": "config", "step": "template"})
        _format_prompt(tg, uid, state)
        return True
    if data == "ongoing:template:remove":
        settings["template"] = None
        if _save_settings(uid, settings):
            _render_home(tg, uid, state, settings)
        else:
            _send_html_message(tg, uid, "Format could not be removed.")
        return True
    if data == "ongoing:button":
        _dismiss_reply_keyboard(tg, uid, state)
        state.update({"flow": "config", "step": "button"})
        _edit_or_send_panel(
            tg, uid, state,
            _panel_text("SET ONGOING BUTTON", [
                "Send or forward a post containing exactly one inline button.",
                "Only its label and button colour will be saved. The previous button will be replaced.",
            ]),
            [],
        )
        return True
    if data == "ongoing:dest:add":
        if len(settings.get("destinations") or []) >= _MAX_DESTINATIONS:
            _render_destinations(tg, uid, state, settings, "Maximum {} destinations already selected.".format(_MAX_DESTINATIONS))
            return True
        _show_picker(tg, uid, state, settings)
        return True
    if data == "ongoing:dest:done":
        _dismiss_reply_keyboard(tg, uid, state)
        _render_destinations(tg, uid, state, settings, "Destination settings saved.")
        return True
    if data.startswith("ongoing:dest:remove:"):
        try:
            selected_id = int(data.rsplit(":", 1)[1])
        except (TypeError, ValueError):
            if callable(answer):
                answer(cq.get("id"), "Invalid destination.", True)
            return True
        updated = [item for item in settings.get("destinations") or [] if int(item.get("id") or 0) != selected_id]
        if len(updated) == len(settings.get("destinations") or []):
            if callable(answer):
                answer(cq.get("id"), "Destination was already removed.")
            _render_destinations(tg, uid, state, settings)
            return True
        settings["destinations"] = updated
        if not _save_settings(uid, settings):
            if callable(answer):
                answer(cq.get("id"), "Could not save this change.", True)
            return True
        _render_destinations(tg, uid, state, settings, "Destination removed.")
        return True
    return False
