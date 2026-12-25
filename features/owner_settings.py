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

from features import anime, anime_autolinks as links, auto_config, change, destination_picker, fake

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
    "fake": ("fake_buttons", "Fake Buttons", ("fake_rows",)),
    "replace_media": ("replace_media", "Replace Media", ()),
    "allpromo": ("allpromo", "All Promo", ()),
    "font": ("font_changer", "Font Changer", ()),
    "details": ("details", "Details", ()),
}
COMMANDS = {"/" + value[0]: key for key, value in FEATURES.items()}
# Ongoing has a dedicated editor instead of installation fields.
EDITABLE = {key for key, (_, _, fields) in FEATURES.items() if fields}
SETTINGS = {"/" + name + "_settings": key for key, value in FEATURES.items()
            if key in EDITABLE for name in (key, value[0])}
SETTINGS.update({"/ong_settings": "ongoing", "/mtproto_settings": "mtproto",
                 "/file_bots_settings": "files"})
SETTINGS_PAGES = frozenset(SETTINGS.values())
PROTECTED = {"/export", "/replace_links", "/add_admin", "/access_settings", "/nonuser_message_settings"}
FIELDS = {
    "post_chat": ("Default channels", "Select a channel. Each new draft can override these defaults."),
    "change_chats": ("Processing chats", "Select a channel or group."),
    "anime_chats": ("Delivery chats", "Select a channel or group."),
    "links_chat": ("Links channel", "Select the channel where the File Bots publish links."),
    "fake_rows": ("Button layout", "Send or forward one message with inline URL or copy buttons. Its rows and labels will be saved."),
    "helpers": ("File Bots", "Send up to 8 compatible File Bot usernames in order, separated by commas."),
    "caption_chat": ("Caption destination", "Select a channel or group."),
    "audio": ("Audio", "Send the default audio line value, up to 80 characters."),
    "branding": ("Branding", "Send the attribution value, up to 80 characters."),
    "button_url": ("Quality button URL", "Send the public HTTP or HTTPS link for Caption."),
}
_LOCK = threading.RLock()
CHAT_LIMITS = {"post_chat": 3, "change_chats": 3, "anime_chats": 8, "caption_chat": 1, "links_chat": 1}
_VERIFIED = {}
_NAMES = {}
_STORE = None
_KEY = {"_id": "installation"}
_FAILURES = {}
_GRANTS = {}


def current(ui):
    post = ui._POST_DEFAULT
    if not isinstance(post, (tuple, list)):
        post = [int(post)] if post else []
    return dict(post_chat=list(post), fake_rows=copy.deepcopy(fake.BUTTONS), change_chats=list(change._FIXED_DESTINATIONS),
                anime_chats=list(anime._FIXED_DESTINATIONS), links_chat=links.DEFAULT_LINKS_CHANNEL,
                helpers=list(links.HELPER_BOTS), caption_chat=ui._CAPTION_DESTINATION,
                audio=auto_config.AUDIO,
                branding=auto_config.BRANDING, button_url=fake.LINK)


def apply(ui, record):
    global _VERIFIED, _NAMES
    values = {**current(ui), **record}
    _NAMES = record.get("chat_names", _NAMES)
    _VERIFIED = record.get("verified", _VERIFIED)
    post = values["post_chat"]
    ui._POST_DEFAULT = list(post) if isinstance(post, (list, tuple)) else ([int(post)] if post else [])
    change._FIXED_DESTINATIONS = tuple(values["change_chats"])
    anime._FIXED_DESTINATIONS = tuple(values["anime_chats"])
    links.DEFAULT_LINKS_CHANNEL = values["links_chat"]
    links.HELPER_BOTS = tuple(values["helpers"])
    ui._CAPTION_DESTINATION = values["caption_chat"]
    auto_config.AUDIO, auto_config.BRANDING = values["audio"], values["branding"]
    fake.LINK = values["button_url"]
    buttons = [[dict(b, url=fake.LINK) for b in row] for row in ui._CAPTION_FAKE_BUTTONS["inline_keyboard"]]
    if "fake_rows" in record:
        fake.BUTTONS = copy.deepcopy(record["fake_rows"])
    elif fake.LINK:
        fake.BUTTONS = copy.deepcopy(buttons)
    ui._CAPTION_FAKE_BUTTONS = {"inline_keyboard": buttons}
    if ui._auto_feature:
        ui._auto_feature._CAPTION_BUTTONS = copy.deepcopy(ui._CAPTION_FAKE_BUTTONS)


def configure(ui, db):
    global _STORE
    _STORE = db["settings"]
    # Copy once, never replace newer settings or delete the source collections.
    for name, key in (("feature_settings", "installation"), ("auto_settings", "auto"),
                      ("ongoing_settings", "ongoing:shared")):
        if not _STORE.find_one({"_id": key}):
            old = db[name].find_one({"_id": key})
            if old:
                _STORE.update_one({"_id": key}, {"$setOnInsert": old}, upsert=True)
    for old in db["ongoing_settings"].find({"_id": {"$regex": "^ongoing:"}}):
        if old.get("_id") != "ongoing:shared":
            _STORE.update_one({"_id": old["_id"]}, {"$setOnInsert": old}, upsert=True)
    apply(ui, _STORE.find_one(_KEY) or {})


def save(ui, key, value, *, name=None):
    with _LOCK:
        if _STORE is None:
            raise ValueError("MongoDB is unavailable. No setting was changed.")
        try:
            changes = {key: value}
            if key in {"anime_chats", "helpers", "links_chat"}:
                changes["verified.files"] = ""
            if name:
                changes["chat_names." + str(name[0])] = name[1]
            _STORE.update_one(_KEY, {"$set": changes}, upsert=True)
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
            if key not in SETTINGS_PAGES:
                continue
            callback = "as:open" if key == "auto" else "cfg:open:" + key
        else:
            if key == "details":
                continue
            callback = key if key in ("font", "post") else "admin_feature:" + key
        actions.append(ui.btn(label, callback))
    if settings:
        actions += [ui.btn("MTProto", "cfg:open:mtproto"), ui.btn("File Bots", "cfg:open:files")]
    result = [actions[i:i+2] for i in range(0, len(actions), 2)]
    if settings:
        result.append([ui.btn("Back", "root")])
    return result


def mt_ready():
    return bool(session_key() and session_key() != _VERIFIED.get("disabled"))


def _configured():
    return all(os.getenv(k, "").strip() for k in ("API_ID", "API_HASH", "MT_SESSION"))


def session_key():
    # Bind verification to the configured identity without storing the credentials.
    if not _configured():
        return ""
    return hashlib.sha256("\0".join(os.environ[k] for k in ("API_ID", "API_HASH", "MT_SESSION")).encode()).hexdigest()


def connected():
    return bool(session_key() and session_key() == _VERIFIED.get("session"))


def route_key():
    return hashlib.sha256(repr((session_key(), tuple(anime._FIXED_DESTINATIONS),
                               tuple(links.HELPER_BOTS), links.DEFAULT_LINKS_CHANNEL)).encode()).hexdigest()


def verified():
    return bool(connected() and anime._FIXED_DESTINATIONS and links.HELPER_BOTS
                and links.DEFAULT_LINKS_CHANNEL and _VERIFIED.get("files") == route_key())


def missing(ui, key, doc=None):
    if key == "anime":
        return [] if verified() else ["verification"]
    if key == "auto":
        from features import auto
        cfg = (doc or auto_config.load(auto._SETTINGS))["settings"]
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


async def _probe_one(client, bot, channel, name):
    async def fresh(peer, after, check):
        while True:
            for msg in await client.get_messages(peer, limit=20):
                if msg.id > after and not getattr(msg, "out", False) and check(msg):
                    return msg
            await asyncio.sleep(0.65)

    try:
        for attempt in range(2):
            command = await client.send_message(bot, "/anime")
            await asyncio.wait_for(fresh(bot, command.id, lambda m:
                "send me the anime" in links._message_text(m).lower()), 15)
            if not attempt:
                await client.send_message(bot, "/cancel")
        await client.send_message(bot, "Verification test\nEpisode: 01\nQuality: 480p")
        panel = await asyncio.wait_for(fresh(bot, command.id, lambda m:
            re.search(r"Files added\s*:\s*1\b", links._message_text(m), re.I)
            and any("generate links" in b.text.lower() for row in m.buttons or [] for b in row)), 30)
        latest = await client.get_messages(channel, limit=1)
        button = next(b for row in panel.buttons for b in row if "generate links" in b.text.lower())
        await button.click()
        await asyncio.wait_for(fresh(bot, command.id, lambda m:
            re.search(r"Anime links completed\s*:\s*1\s*/\s*1\b", links._message_text(m), re.I)), 60)
        await asyncio.wait_for(fresh(channel, latest[0].id if latest else 0, lambda m:
            any(links.helper_link(url, [name]) for url in links._message_urls(m))), 30)
    except Exception:
        await client.send_message(bot, "/cancel")
        raise


async def probe_helpers(names, channel):
    if not names or not channel or not links._RUN_LOCK.acquire(blocking=False):
        raise ValueError("Check the setup and wait for active jobs to finish.")
    client = None
    try:
        api_id, api_hash, session, _ = links._read_settings()
        client = links._make_client(session, api_id, api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            raise ValueError("Reconnect the MTProto account.")
        peer = await client.get_entity(channel)
        if not getattr(peer, "broadcast", False) or getattr(peer, "left", False):
            raise ValueError("Select a links channel this account has joined.")
        await client.get_messages(peer, limit=1)
        for name in names:
            try:
                bot = await client.get_entity("@" + name)
                if not getattr(bot, "bot", False) or getattr(bot, "deleted", False):
                    raise ValueError()
                await _probe_one(client, bot, peer, name)
            except Exception:
                raise ValueError(f"Verification failed at @{name}. Check its replies and the links channel.") from None
    finally:
        try:
            if client:
                await client.disconnect()
        finally:
            links._RUN_LOCK.release()


def test_files(ui, uid, mid):
    route, names, channel = route_key(), links.HELPER_BOTS, links.DEFAULT_LINKS_CHANNEL
    targets = anime._FIXED_DESTINATIONS
    if not targets or not channel or not names:
        return show(ui, uid, "anime", mid, "Complete setup first.")
    save(ui, "verified", dict(_VERIFIED, files=""))
    _panel(ui, uid, mid, "Verifying File Bots", "Waiting for each test link…", [])

    def work():
        try:
            for target in targets:
                if not anime._validate_target(ui.tg, target)[0]:
                    raise ValueError("Check delivery chat permissions.")
            asyncio.run(probe_helpers(names, channel))
            with _LOCK:
                if route != route_key() or not connected():
                    raise ValueError("Setup changed. Verify again.")
                save(ui, "verified", dict(_VERIFIED, files=route))
            notice = f"Verified {len(names)} File Bots and the links channel."
        except Exception as exc:
            notice = str(exc) if type(exc) is ValueError and "@" in str(exc) else "Verification failed. Check access, account and File Bot replies."
        if ui._active_panel_for_chat(uid) == (uid, mid):
            show(ui, uid, "anime", mid, notice)
        else:
            ui.send(uid, notice)

    threading.Thread(target=work, daemon=True).start()


def show(ui, uid, key, mid=None, notice=""):
    ui._clear_session(uid)
    if key not in SETTINGS_PAGES:
        return ui.settings_menu(uid, uid, mid)
    if key == "ongoing":
        return ui._feature_panel_call(ui._ongoing_feature, "open_settings", ui.tg, uid, mid)
    if key == "auto":
        from features import auto, auto_settings
        try:
            doc = auto_config.load(auto._SETTINGS, editor=True)
            needed = missing(ui, key, doc)
            if not needed or doc.get("validation_error"):
                return auto_settings._open(ui, uid, mid, doc=doc)
        except auto_config.SettingsError as exc:
            print("AUTO SETTINGS VALIDATION", str(exc)[:180], flush=True)
            return ui.send(uid, html.escape(str(exc)))
    buttons = []
    lines = [notice] if notice else []
    if key == "mtproto":
        title = "MTProto setup"
        missing_keys = [k for k in ("API_ID", "API_HASH", "MT_SESSION") if not os.getenv(k, "").strip()]
        lines.append("Missing in hosting · " + ", ".join(missing_keys) if missing_keys else
                     "MT_SESSION configured. Use Existing Session to verify the account without requesting a login code.")
        lines.append("Keep session keys and login codes out of chat.")
        buttons.append([ui.btn("Use Existing Session", "cfg:verify:mtproto"),
                        ui.btn("New Login", "cfg:new:mtproto")])
        if connected():
            lines.append("Verified account · " + _VERIFIED.get("id", ""))
            buttons.append([ui.btn("Disconnect", "cfg:disconnect:mtproto")])
        buttons.append([ui.btn("Replace account", "cfg:replace:mtproto")])
        buttons.append([ui.btn("Anime setup", "cfg:open:anime")])
        fields = ()
    elif key == "files":
        title, fields = "File Bots", ("links_chat", "helpers")
        lines.append("Start each compatible File Bot with the connected account. Give it access to the source and links channel.")
        buttons.append([ui.btn("MTProto setup", "cfg:open:mtproto")])
    elif key in FEATURES:
        _, title, fields = FEATURES[key]
        title += " settings"
        if key == "auto":
            fields = needed
            lines.append("Complete shared defaults first. Auto uses reverse processing order initially. Saved Auto revisions remain independent.")
        if key in {"auto", "anime"}:
            buttons.append([ui.btn("MTProto setup", "cfg:open:mtproto")])
        if key == "post":
            lines.append("Applies only to new drafts. Remove or change the destination in each draft.")
        if key in {"change", "anime", "caption"}:
            lines.append("These defaults also seed first-time Auto setup. Review saved Auto routes separately.")
    else:
        return
    values = current(ui)
    if key in ("anime", "files"):
        lines.append("Verified" if verified() else "Verification required before /anime.")
        if not connected():
            fields = ()
            lines.append("Verify the MTProto account first.")
        elif not values["helpers"]:
            fields = ("helpers",)
        elif not values["links_chat"]:
            fields = ("helpers", "links_chat")
        elif all(values[k] for k in FEATURES["anime"][2]):
            buttons.insert(0, [ui.btn("Verify all File Bots", "cfg:confirm:files")])
        elif key == "files":
            buttons.append([ui.btn("Delivery chats", "cfg:open:anime")])
    controls = []
    for field in fields:
        val = values[field]
        title_field = FIELDS[field][0]
        if field in CHAT_LIMITS:
            ids = val if isinstance(val, list) else ([val] if val else [])
            lines.append(f"{title_field} · {len(ids)}/{CHAT_LIMITS[field]}")
            for index, chat_id in enumerate(ids):
                label = _NAMES.get(str(chat_id)) or str(chat_id)
                lines.append(f"{index+1}. {label}")
                controls.append([ui.btn(f"Replace {index+1}", f"cfg:edit:{key}:{field}:{chat_id}"),
                                 ui.btn(f"Remove {index+1}", f"cfg:remove:{key}:{field}:{chat_id}")])
            if len(ids) < CHAT_LIMITS[field]:
                controls.append([ui.btn("Add " + title_field, f"cfg:edit:{key}:{field}")])
            continue
        if field == "fake_rows":
            val = "\n".join(" | ".join(b["text"] for b in row) for row in val)[:1400]
        if isinstance(val, list):
            val = ", ".join(map(str, val))
        lines.append(title_field + " · " + str(val or "Not set"))
        row = [ui.btn(("Replace " if val else "Add ") + title_field, f"cfg:edit:{key}:{field}")]
        if val:
            row.append(ui.btn("Remove", f"cfg:remove:{key}:{field}"))
        controls.append(row)
    buttons = controls + buttons
    buttons.append([ui.btn("Back", "settings")])
    return _panel(ui, uid, mid, title, "\n".join(lines), buttons)


def keyboard_from_post(ui, msg):
    markup = ui._ongoing_feature._source_markup(msg) or {}
    rows = markup.get("inline_keyboard") or []
    if not rows or any(not row or len(row) > 8 for row in rows) or sum(map(len, rows)) > 100:
        raise ValueError("Send a post with 1–100 inline buttons and up to eight per row.")
    result = []
    for row in rows:
        clean = []
        for b in row:
            if not b.get("text") or not (b.get("url") or (b.get("copy_text") or {}).get("text")):
                raise ValueError("Only URL and copy buttons can be reused. The prior layout is unchanged.")
            item = {k: b[k] for k in ("text", "style", "icon_custom_emoji_id", "url", "copy_text") if b.get(k)}
            item["_preserve_button_content"] = True
            clean.append(item)
        result.append(clean)
    return result


def parse(ui, field, msg):
    if field == "fake_rows":
        return keyboard_from_post(ui, msg)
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
    raise ValueError("Select a chat using the picker.")


def select_chat(ui, uid, state, msg):
    field = state["field"]
    shared = destination_picker.selection(ui.tg, uid, state, msg)
    kind = destination_picker.selected_kind(state, shared.get("request_id"))
    if not kind or (field in ("post_chat", "links_chat") and kind != "channel"):
        raise ValueError("Select a chat with the current picker.")
    chat_id = int(shared["chat_id"])
    if field == "links_chat":
        result = ui.tg("getChat", {"chat_id": chat_id})
        info = result.get("result") or {}
        if not result.get("ok") or info.get("type") != "channel":
            raise ValueError("The bot needs access to this channel.")
    else:
        ok, reason, info, _ = anime._validate_target(ui.tg, chat_id)
        if not ok or (info.get("type") == "channel") != (kind == "channel"):
            raise ValueError(reason or "Select a valid chat.")
    name = (chat_id, info.get("title") or shared.get("title") or str(chat_id))
    values = current(ui)[field]
    if not isinstance(values, list):
        return chat_id, name
    previous = state.get("replace")
    if previous is not None:
        if previous not in values:
            raise ValueError("This chat has already been removed.")
        values[values.index(previous)] = chat_id
    else:
        values.append(chat_id)
    if len(set(values)) != len(values) or len(values) > CHAT_LIMITS[field]:
        raise ValueError("Already selected or the limit has been reached.")
    return values, name


def callback(ui, uid, mid, data):
    _, action, key, *fields = data.split(":")
    if ui._session(uid).get("picker"):
        ui._dismiss_native_reply_keyboard(uid)
    if key not in SETTINGS_PAGES or action == "toggle":
        # Retired controls on old Telegram panels cannot change Start visibility.
        ui._clear_session(uid)
        return ui.settings_menu(uid, uid, mid)
    allowed = ("helpers", "links_chat") if key == "files" else FEATURES.get(key, ("", "", ()))[2]
    if action in {"edit", "remove"}:
        if not fields or fields[0] not in allowed:
            return
        field = fields[0]
        if key in {"anime", "files"} and not connected():
            return show(ui, uid, "mtproto", mid)
        if action == "remove":
            val = current(ui)[field]
            if field in CHAT_LIMITS:
                target = int(fields[1])
                if isinstance(val, list):
                    if target not in val:
                        return
                    val.remove(target)
                elif val == target:
                    val = 0
                else:
                    return
            else:
                val = [] if isinstance(val, list) else ""
            save(ui, field, val)
            return show(ui, uid, key, mid, "Removed.")
        state = dict(flow="installation", field=field, page=key, mid=mid)
        if field in CHAT_LIMITS:
            if len(fields) == 2:
                state["replace"] = int(fields[1])
            kb = destination_picker.keyboard(state)
            kb["keyboard"] = [kb["keyboard"][0][:1 if field in ("post_chat", "links_chat") else 2]]
            result = ui.tg("sendMessage", {"chat_id": uid, "text": ui.PICKER_TEXT,
                                           "parse_mode": "HTML", "reply_markup": kb})
            if not result.get("ok"):
                return ui.send(uid, "Could not open the picker. Try again.")
            state["picker"] = True
        ui._set_session(uid, state)
        prompt = FIELDS[field][1]
        if field in CHAT_LIMITS:
            prompt += " Use the picker or forward a post from a chat you manage."
        return _panel(ui, uid, mid, FIELDS[field][0], prompt,
                      [[ui.btn("Back", "cfg:open:" + key)]])
    if key == "mtproto" and action in {"new", "replace"}:
        if action == "new":
            title = "New MTProto login"
            instructions = ("1. Get API_ID and API_HASH from my.telegram.org/apps.\n"
                            "2. On your own computer run python -m scripts.mtproto_auth and sign in locally.\n"
                            "3. Save API_ID, API_HASH and the resulting MT_SESSION in Render. Restart and verify here.")
        else:
            title = "Use a saved MT_SESSION"
            instructions = ("Save the existing Telethon StringSession as MT_SESSION alongside API_ID and API_HASH "
                            "in Render. Restart the service and use Existing Session. "
                            "You can check the session locally with python -m scripts.mtproto_auth --existing.")
        return _panel(ui, uid, mid, title, instructions + "\nNever send credentials in chat.",
                      [[ui.btn("Back", "cfg:open:mtproto")]])
    if action == "disconnect":
        save(ui, "verified", {"disabled": session_key()})
        return show(ui, uid, key, mid, "Disconnected. Remove MT_SESSION in hosting or revoke it under Telegram Devices to sign out.")
    if action == "confirm" and not connected():
        return show(ui, uid, "mtproto", mid)
    if action == "confirm" and connected():
        return _panel(ui, uid, mid, "Verify File Bots",
                      "This runs /anime, /cancel, then /anime with one test message per bot. Each bot will publish a test link in the links channel. Only continue if these chats are idle.\n"
                      + ", ".join(links.HELPER_BOTS),
                      [[ui.btn("Run test", "cfg:verify:files:" + route_key()[:12])],
                       [ui.btn("Back", "cfg:open:anime")]])
    if action == "verify":
        if key == "files":
            if not connected() or fields != [route_key()[:12]]:
                return show(ui, uid, "anime", mid, "Setup changed. Review and verify again.")
            return test_files(ui, uid, mid)
        if key != "mtproto":
            return
        if not _configured():
            return callback(ui, uid, mid, "cfg:replace:mtproto")
        try:
            account = asyncio.run(verify_account())
        except Exception:
            return show(ui, uid, key, mid, "Could not verify MT_SESSION. Check connectivity and credentials. If revoked, replace the session or use New Login.")
        save(ui, "verified", {"session": session_key(), "id": account,
                              "files": _VERIFIED.get("files", "") if connected() else ""})
        return show(ui, uid, "anime", mid, "Account verified.")
    return show(ui, uid, key, mid)


def receive(ui, uid, state, msg):
    mid = state["mid"]
    if ui._active_panel_for_chat(uid) != (uid, mid):
        ui._clear_session(uid)
        return
    field = state["field"]
    try:
        with _LOCK:
            if field in CHAT_LIMITS:
                value, name = select_chat(ui, uid, state, msg)
                save(ui, field, value, name=name)
            else:
                save(ui, field, parse(ui, field, msg))
    except ValueError as exc:
        return _panel(ui, uid, mid, FIELDS[field][0], str(exc),
                      [[ui.btn("Back", "cfg:open:" + state["page"])]])
    if state.get("picker"):
        ui._dismiss_native_reply_keyboard(uid)
    ui.tg("deleteMessage", {"chat_id": uid, "message_id": msg.get("message_id")})
    return show(ui, uid, state["page"], mid, "Saved.")


def default_password_matches(raw):
    derived = hashlib.pbkdf2_hmac("sha256", raw, b"owner-actions-v1", 600000)
    return hmac.compare_digest(derived.hex(), "6fa76c95795963f8bf9063ceab00d67480b061511781674da31f5ac16db68da8")


def challenge(ui, uid, command):
    if command not in PROTECTED or not ui.is_admin(uid):
        return
    configured = os.getenv("PASS")
    if configured and default_password_matches(configured.encode()):
        ui._clear_session(uid)
        return _run_protected(ui, uid, command)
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
        valid = default_password_matches(raw)
    if not valid:
        _FAILURES.setdefault(uid, []).append(now)
        return challenge(ui, uid, state["action"])
    _FAILURES.pop(uid, None)
    return _run_protected(ui, uid, state["action"])


def _run_protected(ui, uid, action):
    if not ui.is_admin(uid) or action not in PROTECTED:
        return
    if action == "/export":
        return ui._export_database_data(uid, uid)
    if action in {"/access_settings", "/nonuser_message_settings"}:
        _GRANTS[uid] = action
        return ui.users_menu(uid) if action == "/access_settings" else ui.nonuser_settings(uid)
    if action == "/add_admin" and not mt_ready():
        return show(ui, uid, "mtproto")
    _GRANTS[uid] = action
    feature = ui._scan_feature if action == "/replace_links" else ui._addadmin_feature
    request = {"message_id": 0, "chat": {"id": uid, "type": "private"},
               "from": {"id": uid}, "text": action}
    return ui._feature_panel_call(feature, "handle_message", request, ui.tg, ui.is_admin, ui.ADMIN_IDS)
