"""One shared configuration per bot installation, accessible only to its owners."""
import asyncio
import copy
import hashlib
import hmac
import html
import os
import re
import threading
import time
from urllib.parse import urlsplit

from features import anime, anime_autolinks as links, auto_config, change, extract, fake

# Menu key, public command, display name and editable installation defaults.
FEATURES = {
    "post": ("post", "Post", ("post_chat",)),
    "edit": ("edit", "Edit Post", ()),
    "auto": ("auto", "Auto", ("change_chats", "anime_chats", "links_chat", "helpers", "audio", "branding")),
    "anime": ("anime", "Anime", ("anime_chats", "links_chat", "helpers")),
    "change": ("change", "Change", ("change_chats",)),
    "ongoing": ("ongoing", "Ongoing", ()),
    "copy": ("copy_messages", "Copy Messages", ()),
    "caption": ("caption", "Caption", ("caption_chat", "audio", "branding", "button_url")),
    "fake": ("fake_buttons", "Fake Buttons", ("button_url",)),
    "extract": ("extract", "Extract", ("extract_chat",)),
    "replace_media": ("replace_media", "Replace Media", ()),
    "allpromo": ("allpromo", "All Promo", ()),
    "add_admin": ("add_admin", "Add Admin", ()),
    "font": ("font_changer", "Font Changer", ()),
    "details": ("details", "Details", ()),
}
COMMANDS = {"/" + value[0]: key for key, value in FEATURES.items()}
SETTINGS = {"/" + name + "_settings": key for key, value in FEATURES.items()
            for name in (key, value[0]) if key != "ongoing"}
SETTINGS.update({"/access_settings": "access", "/nonuser_message_settings": "nonuser",
                 "/ong_settings": "ongoing", "/mtproto_settings": "mtproto",
                 "/file_bots_settings": "files", "/copy_message_settings": "copy"})
PROTECTED = {"/export", "/replace_links"}
FIELDS = {
    "post_chat": ("Default destination", "Send one channel ID or forward a channel post. Send off to choose per draft."),
    "change_chats": ("Processing chats", "Send up to 8 chat IDs in order, separated by commas."),
    "anime_chats": ("Delivery chats", "Send up to 8 chat IDs in order, separated by commas."),
    "links_chat": ("Links channel", "Forward a post from the File Bots output channel or send its ID."),
    "helpers": ("File Bots", "Send up to 8 compatible File Bot usernames in order, separated by commas."),
    "caption_chat": ("Caption destination", "Send one chat ID or forward a channel post."),
    "extract_chat": ("Extract destination", "Send one chat ID or forward a channel post."),
    "audio": ("Audio", "Send the default audio line value, up to 80 characters."),
    "branding": ("Branding", "Send the attribution value, up to 80 characters."),
    "button_url": ("Quality button URL", "Send the public HTTP or HTTPS link for Caption and Fake Buttons."),
}
_LOCK = threading.RLock()
_HIDDEN = set()
_STORE = None
_KEY = {"_id": "installation"}
_FAILURES = {}


def current(ui):
    return dict(post_chat=ui._POST_DEFAULT, change_chats=list(change._FIXED_DESTINATIONS),
                anime_chats=list(anime._FIXED_DESTINATIONS), links_chat=links.DEFAULT_LINKS_CHANNEL,
                helpers=list(links.HELPER_BOTS), caption_chat=ui._CAPTION_DESTINATION,
                extract_chat=extract.FIXED_DESTINATION_ID, audio=auto_config.AUDIO,
                branding=auto_config.BRANDING, button_url=fake.LINK)


def apply(ui, record):
    global _HIDDEN
    values = {**current(ui), **record}
    _HIDDEN = set(values.get("hidden", _HIDDEN))
    ui._POST_DEFAULT = str(values["post_chat"] or "")
    change._FIXED_DESTINATIONS = tuple(values["change_chats"])
    anime._FIXED_DESTINATIONS = tuple(values["anime_chats"])
    links.DEFAULT_LINKS_CHANNEL = values["links_chat"]
    links.HELPER_BOTS = tuple(values["helpers"])
    ui._CAPTION_DESTINATION = values["caption_chat"]
    extract.FIXED_DESTINATION_ID = values["extract_chat"]
    auto_config.AUDIO, auto_config.BRANDING = values["audio"], values["branding"]
    fake.LINK = values["button_url"]
    buttons = [[dict(b, url=fake.LINK) for b in row] for row in fake.BUTTONS]
    fake.BUTTONS = buttons
    ui._CAPTION_FAKE_BUTTONS = {"inline_keyboard": copy.deepcopy(buttons)}
    if ui._auto_feature:
        ui._auto_feature._CAPTION_BUTTONS = copy.deepcopy(ui._CAPTION_FAKE_BUTTONS)


def configure(ui, db):
    global _STORE
    _STORE = db["feature_settings"]
    apply(ui, _STORE.find_one(_KEY) or {})


def save(ui, key, value):
    with _LOCK:
        if _STORE is None:
            raise ValueError("MongoDB is unavailable. No setting was changed.")
        try:
            _STORE.update_one(_KEY, {"$set": {key: value}}, upsert=True)
            record = _STORE.find_one(_KEY)
        except Exception:
            raise ValueError("Could not verify the save. Check MongoDB and reopen settings.") from None
        if not record or record.get(key) != value:
            raise ValueError("Settings changed. Reopen this page.")
        apply(ui, record)


def rows(ui, settings=False):
    actions = []
    for key, (_, label, _) in FEATURES.items():
        if settings:
            callback = "as:open" if key == "auto" else "cfg:open:" + key
        elif key in _HIDDEN:
            continue
        else:
            callback = key if key in ("font", "post") else "admin_feature:" + key
        actions.append(ui.btn(label, callback))
    if settings:
        actions += [ui.btn("MTProto", "cfg:open:mtproto"), ui.btn("File Bots", "cfg:open:files")]
    else:
        actions += [ui.btn("Drafts", "admin_feature:drafts"), ui.btn("Settings", "settings")]
    result = [actions[i:i+2] for i in range(0, len(actions), 2)]
    result.append([ui.btn("Access", "users", emoji_key="5942877472163892475"),
                   ui.btn("Non-user message", "nonuser_message")])
    if settings:
        result.append([ui.btn("Back", "root")])
    return result


def mt_ready():
    return all(os.getenv(k, "").strip() for k in ("API_ID", "API_HASH", "MT_SESSION"))


def missing(ui, key):
    if key == "auto":
        from features import auto
        cfg = auto_config.load(auto._SETTINGS)["settings"]
        return [k for k, field in zip(FEATURES[key][2], ("processing", "delivery", "links_channel",
                                                       "helpers", "audio", "branding")) if not cfg[field]]
    if key in {"post", "ongoing"}:
        return []
    values = current(ui)
    return [k for k in FEATURES[key][2] if not values[k]]


def _panel(ui, uid, mid, title, body, buttons):
    text = "<b><u>" + html.escape(title.upper()) + "</u></b>\n\n<i>" + html.escape(body) + "</i>"
    if mid:
        return ui.edit(uid, mid, text, buttons, uid=uid)
    return ui.command_panel_send(uid, uid, text, buttons)


async def verify_account():
    api_id, api_hash, session, _ = links._read_settings()
    client = links._make_client(session, api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ValueError("Not authorized.")
        me = await client.get_me()
        return str(me.id)
    finally:
        await client.disconnect()


def show(ui, uid, key, mid=None, notice=""):
    ui._clear_session(uid)
    if key == "access":
        return ui.users_menu(uid, mid)
    if key == "nonuser":
        return ui.nonuser_settings(uid, mid)
    if key == "ongoing":
        return ui._feature_panel_call(ui._ongoing_feature, "open_settings", ui.tg, uid, mid)
    if key == "auto" and not missing(ui, key):
        from features import auto_settings
        return auto_settings._open(ui, uid, mid)
    buttons = []
    lines = [notice] if notice else []
    if key == "mtproto":
        title = "MTProto setup"
        lines.extend(["1. Create an application at my.telegram.org/apps.",
                      "2. On your own computer install the project requirements and run python -m scripts.mtproto_auth.",
                      "3. Enter API ID, API hash, phone and login code locally. Add API_ID, API_HASH and MT_SESSION to your hosting environment and restart.",
                      "4. Verify here. Never send a session or login code in Telegram.",
                      "Environment keys present" if mt_ready() else "Setup incomplete"])
        buttons.append([ui.btn("Verify account", "cfg:verify:mtproto")])
        buttons.append([ui.btn("File Bots", "cfg:open:files")])
        fields = ()
    elif key == "files":
        title, fields = "File Bots", ("links_chat", "helpers")
        lines.append("Start each compatible File Bot with the connected account. Give it access to the source and links channel.")
        buttons.append([ui.btn("Check access", "cfg:verify:files")])
    elif key in FEATURES:
        _, title, fields = FEATURES[key]
        title += " settings"
        if key == "auto":
            fields = missing(ui, key)
            lines.append("Complete shared defaults first. Auto uses reverse processing order initially. Saved Auto revisions remain independent.")
        if key in {"auto", "anime", "add_admin"}:
            buttons.append([ui.btn("MTProto setup", "cfg:open:mtproto")])
        if key == "copy":
            lines.append("Destination reuse lasts only until a new command starts.")
        if key == "post":
            lines.append("Applies only to new drafts. Remove or change the destination in each draft.")
        if key in {"change", "anime", "caption"}:
            lines.append("These defaults also seed first-time Auto setup. Review saved Auto routes separately.")
        if key != "auto":
            buttons.append([ui.btn("Show on Start" if key in _HIDDEN else "Hide from Start", "cfg:toggle:" + key)])
            buttons.append([ui.btn("Open " + FEATURES[key][1],
                                   key if key in ("post", "font") else "admin_feature:" + key)])
            lines.append("Start menu · " + ("Hidden" if key in _HIDDEN else "Visible"))
    else:
        return
    values = current(ui)
    for field in fields:
        val = values[field]
        if isinstance(val, list):
            val = ", ".join(map(str, val))
        lines.append(FIELDS[field][0] + " · " + str(val or "Not set"))
        buttons.insert(0, [ui.btn(FIELDS[field][0], "cfg:edit:" + key + ":" + field)])
    buttons.append([ui.btn("Back", "settings")])
    return _panel(ui, uid, mid, title, "\n".join(lines), buttons)


def parse(ui, field, msg):
    text = (msg.get("text") or "").strip()
    if field in ("audio", "branding"):
        if not 1 <= len(text) <= 80 or re.search(r"[{}\r\n\x00]", text):
            raise ValueError(FIELDS[field][1])
        return text
    if field == "button_url":
        url = urlsplit(text)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or len(text) > 512 or re.search(r"[\s\\]", text):
            raise ValueError(FIELDS[field][1])
        return text
    parts = [v for v in re.split(r"[,\s]+", text) if v]
    if field == "helpers":
        names = [v.lstrip("@") for v in parts]
        if not (1 <= len(names) <= 8 and len(set(n.lower() for n in names)) == len(names)
                and all(re.fullmatch(r"[a-z][a-z0-9_]{1,28}bot", n, re.I) for n in names)):
            raise ValueError(FIELDS[field][1])
        return names
    origin = (msg.get("forward_origin") or {}).get("chat") or msg.get("forward_from_chat") or {}
    if origin.get("id"):
        parts = [str(origin["id"])]
    elif field == "post_chat" and text.casefold() == "off":
        return ""
    multiple = field.endswith("_chats")
    if not 1 <= len(parts) <= (8 if multiple else 1) or not all(re.fullmatch("-[1-9][0-9]{0,15}", p) for p in parts):
        raise ValueError(FIELDS[field][1])
    ids = list(map(int, parts))
    if len(set(ids)) != len(ids) or min(ids) <= -(2**52):
        raise ValueError("Use distinct valid chat IDs.")
    bot_id = None
    for chat in ids:
        if field == "links_chat":
            result = ui.tg("getChat", {"chat_id": chat})
            if not result.get("ok") or result["result"].get("type") != "channel":
                raise ValueError("The bot cannot access this links channel.")
            continue
        ok, reason, info, bot_id = anime._validate_target(ui.tg, chat, bot_id)
        if not ok or field == "post_chat" and info.get("type") != "channel":
            raise ValueError(reason or "Choose a channel for the default post destination.")
    return ids if multiple else ids[0]


def callback(ui, uid, mid, data):
    _, action, key, *fields = data.split(":")
    if action == "edit" and len(fields) == 1 and fields[0] in FIELDS:
        field = fields[0]
        ui._set_session(uid, dict(flow="installation", field=field, page=key, mid=mid))
        return _panel(ui, uid, mid, FIELDS[field][0], FIELDS[field][1],
                      [[ui.btn("Back", "cfg:open:" + key)]])
    if action == "toggle" and key in FEATURES:
        save(ui, "hidden", sorted(_HIDDEN ^ {key}))
    if action == "verify":
        try:
            if key == "files":
                cfg = auto_config.defaults()
                if not all(cfg[k] for k in ("processing", "links_channel", "helpers")):
                    return show(ui, uid, key, mid, "Configure Change, links channel and File Bots first.")
                asyncio.run(links.check_peers(cfg))
                notice = "File Bots and source access verified."
            else:
                notice = "Connected Telegram account " + asyncio.run(verify_account())
        except Exception:
            notice = "Verification failed. Check the session, account permissions and bot names."
        return show(ui, uid, key, mid, notice)
    return show(ui, uid, key, mid)


def receive(ui, uid, state, msg):
    mid = state["mid"]
    if ui._active_panel_for_chat(uid) != (uid, mid):
        ui._clear_session(uid)
        return
    try:
        value = parse(ui, state["field"], msg)
        save(ui, state["field"], value)
    except ValueError as exc:
        return _panel(ui, uid, mid, FIELDS[state["field"]][0], str(exc),
                      [[ui.btn("Back", "cfg:open:" + state["page"])]])
    ui.tg("deleteMessage", {"chat_id": uid, "message_id": msg.get("message_id")})
    return show(ui, uid, state["page"], mid, "Saved.")


def challenge(ui, uid, command):
    now = time.monotonic()
    recent = [t for t in _FAILURES.get(uid, []) if now - t < 300]
    _FAILURES[uid] = recent
    if len(recent) >= 5:
        return ui.command_panel_send(uid, uid, "Too many attempts. Try again in five minutes.")
    ui._set_session(uid, dict(flow="password", action=command, deadline=now + 120))
    return ui.command_panel_send(uid, uid, "<b><u>PASSWORD REQUIRED</u></b>\n\n<i>Send the password within two minutes or use /cancel.</i>")


def unlock(ui, uid, state, msg):
    ui.tg("deleteMessage", {"chat_id": uid, "message_id": msg.get("message_id")})
    ui._clear_session(uid)
    now = time.monotonic()
    if state["action"] not in PROTECTED or now >= state["deadline"] or ui._forwarded(msg):
        return ui.send(uid, "Request expired. Start again.")
    raw = (msg.get("text") or "").encode()
    custom = os.getenv("OWNER_ACTION_PASSWORD")
    if custom:
        valid = hmac.compare_digest(raw, custom.encode())
    else:
        derived = hashlib.pbkdf2_hmac("sha256", raw, b"owner-actions-v1", 600000)
        valid = hmac.compare_digest(derived.hex(), "6fa76c95795963f8bf9063ceab00d67480b061511781674da31f5ac16db68da8")
    if not valid:
        _FAILURES.setdefault(uid, []).append(now)
        return challenge(ui, uid, state["action"])
    _FAILURES.pop(uid, None)
    if state["action"] == "/export":
        return ui._export_database_data(uid, uid)
    request = {"message_id": 0, "chat": {"id": uid, "type": "private"},
               "from": {"id": uid}, "text": "/replace_links"}
    return ui._feature_panel_call(ui._scan_feature, "handle_message", request, ui.tg, ui.is_admin, ui.ADMIN_IDS)
