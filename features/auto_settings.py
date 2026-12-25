"""Owner DM editor. Buttons are single-panel capabilities, scoped to a draft."""

import copy
import html
import io
import os
import platform
import re
import secrets

from core import telegram_limits
from features import anime, auto, auto_config as config, change, destination_picker
from ui import preview

GROUPS = {
    "Post Templates": (*config.TEMPLATES, "audio", "branding"),
    "Media": (*config.PHOTOS, "caption_above", "allow_video_documents"),
    "Quality": ("qualities", "button_columns"),
    "Post Extras": config.STICKERS,
    "Destinations": config.DESTINATIONS,
    "File Bots": ("helpers", "metadata_batch", "prompt_timeout", "count_timeout", "forward_delay_ms"),
    "Processing": ("scan_batch", "scan_workers", "media_workers", "scan_progress", "episode_progress"),
    "Validation": ("episode_prefixes", "season_prefixes"),
    "Delivery": ("season_heading_enabled", "episode_heading_enabled"),
}
LABELS = {
    "season_sticker": "After Season Details",
    "episode_sticker": "After Each Episode",
    "processing": "Processing and backups",
    "delivery": "Final delivery",
    "links_channel": "File Bot output",
    "helpers": "File Bot usernames",
    "qualities": "Required qualities",
    "caption_above": "Caption above media",
    "season_heading_enabled": "Season heading",
    "episode_heading_enabled": "Episode heading",
    "prompt_timeout": "Prompt timeout (s)",
    "count_timeout": "Count timeout (s)",
    "forward_delay_ms": "Forward delay (ms)",
    "scan_progress": "Progress every N IDs",
    "episode_progress": "Progress every N episodes",
}
QUALITY_FIELDS = ("name", "caption", "button", "aliases", "field_aliases", "helper")


def label(k):
    return LABELS.get(k, k.replace("_", " ").title())


def _owner(ui, uid, chat):
    return (
        uid > 0
        and uid in ui.ADMIN_IDS
        and ui.is_admin(uid)
        and chat.get("type") == "private"
        and chat.get("id") == uid
    )


def _describe(k, v):
    if k in config.TEMPLATES:
        return "Shared /caption" if v is None else "Custom · " + v["text"]
    if k in config.STICKERS:
        return " → ".join(f"{i}. {x['kind'].replace('_', ' ').title()}" for i, x in enumerate(v, 1)) or "Empty"
    if k in config.PHOTOS:
        return v or "Season Details cover for each task"
    if k == "qualities":
        return " → ".join(q["name"] for q in v)
    if type(v) is bool:
        return "Enabled" if v else "Disabled"
    if isinstance(v, list):
        return ", ".join(map(str, v)) or "None"
    return str(v)


def sequence(c):
    starter = (["Season heading"] if c["season_heading_enabled"] else []) + ["Original Season Details"]
    episode = (["Episode heading"] if c["episode_heading_enabled"] else []) + [
        "Poster with " + _describe("qualities", c["qualities"]) + " buttons"
    ]
    starter.extend(x["kind"].title() for x in c["season_sticker"])
    episode.extend(x["kind"].title() for x in c["episode_sticker"])
    return (
        "Starting at episode 1\n"
        + " → ".join(starter)
        + "\n\nEach episode in order\n"
        + " → ".join(episode)
    )


def _panel(ui, uid, state, screen, title, body, rows):
    """Install a fresh set of valid actions only after Telegram accepted the edit."""
    nonce = secrets.token_hex(5)
    actions = {}
    keyboard = []
    for row in rows:
        buttons = []
        for name, action in row:
            data = f"as:{nonce}:{len(actions)}"
            actions[data] = action
            buttons.append(ui.btn(name, data))
        keyboard.append(buttons)
    text = ui.ui_format.panel(title + "\n\n" + html.escape(body[:3300], quote=False))
    mid = state.get("mid")
    if mid:
        # Use shared markup and panel transforms. Keep a direct root free of Back.
        result = ui.tg(
            "editMessageText",
            {
                "chat_id": uid,
                "message_id": mid,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": ui.kb(keyboard),
                "_cleanup_after_edit": True,
            },
        )
    else:
        result = ui.command_panel_send(uid, uid, text, keyboard)
    config.require(result.get("ok"), "Panel update failed. Try again.")
    mid = mid or result["result"]["message_id"]
    if state.pop("picker", False):
        ui._dismiss_native_reply_keyboard(uid)
    state.pop("waiting", None)
    state.pop("preview", None)
    state.update(flow="auto_settings", mid=mid, actions=actions, screen=screen)
    ui._set_session(uid, state)


def _open(ui, uid, mid=None, doc=None):
    doc = doc or config.load(auto._SETTINGS, editor=True)
    state = dict(
        draft=copy.deepcopy(doc["settings"]),
        saved=doc["settings"],
        revision=doc["revision"],
        mid=mid,
        parent=bool(mid),
        validation_error=doc.get("validation_error"),
        history=[x["revision"] for x in doc["history"]],
    )
    _show(ui, uid, state, "root")


def _show(ui, uid, state, page):
    cfg = state["draft"]
    key = state.get("key")
    group = state.get("group")
    rows = []

    def add(name, action):
        rows.append([(name, action)])

    def pairs(items):
        rows.extend(items[i : i + 2] for i in range(0, len(items), 2))

    title, body = "Auto settings", f"Revision {state['revision']} · Changes apply to newly queued tasks."
    if page == "root":
        if state.get("validation_error"):
            body += "\n\nCheck saved settings before running Auto. " + state["validation_error"]
        pairs([(name, "group:" + name) for name in GROUPS])
        rows.append([("View Settings", "view"), ("Import / Export", "backup")])
        add("Reset Defaults", "reset_all")
        if state["parent"]:
            add("Back", "parent")
    elif page == "view":
        title = "Current settings"
        sha = os.getenv("RENDER_GIT_COMMIT", "")
        release = sha if re.fullmatch("[a-fA-F0-9]{40}", sha) else "Unavailable"
        body = f"Python {platform.python_version()} · Revision {state['revision']}\nCommit {release}\n\n"
        body += "\n".join(f"{label(k)} · {_describe(k, v)[:72]}" for k, v in cfg.items())
        add("Back", "root")
    elif page == "backup":
        title = "Import / Export"
        body = "Use a versioned JSON backup from this bot. Each save keeps up to ten previous revisions."
        rows.append([("Export", "export"), ("Import", "input:import")])
        if state["history"]:
            pairs([(f"Restore {r}", f"restore:{r}") for r in state["history"]])
        add("Back", "root")
    elif page == "group":
        title = group
        body = sequence(cfg) if group == "Delivery" else f"Choose a setting to review or update in {group.lower()}."
        pairs([(label(k), "field:" + k) for k in GROUPS[group]])
        if group in ("Validation", "Quality"):
            add("Test detection", "input:detect")
        if group in ("File Bots", "Destinations"):
            add("Check access", "check")
        add("Back", "root")
    elif page == "field":
        title, value = label(key), cfg[key]
        body = _describe(key, value)
        if key in config.TEMPLATES:
            body += "\n\n" + " ".join("{" + x + "}" for x in config.placeholders(key))
            if key != "season_heading":
                body += "\nCount tokens also support starts, padding, full labels and multipliers."
            if key == "video_caption":
                body += "\nInclude Episode and Quality labels for File Bot matching."
            add("Use Custom Auto Template", "input:edit")
            if value is not None:
                add("Use Existing Shared Template", "reset")
            add("Preview", "preview")
        elif key in config.STICKERS:
            body += f"\n\n{len(value)}/5 items. Sent in order. Leave empty to skip."
            if len(value) < 5:
                add("Add Item", "input:edit")
            if value:
                add("Preview", "preview")
            for i, item in enumerate(value):
                row = [(f"Remove {i + 1}", f"remove:{i}")]
                if i:
                    row.append((f"Move {i + 1} up", f"raise:{i}"))
                rows.append(row)
        elif key in config.PHOTOS:
            add("Replace photo", "input:edit")
            if value:
                add("Preview", "preview")
        elif key == "qualities":
            pairs([(q["name"], f"quality:{i}") for i, q in enumerate(value)])
            add("Add Quality", "input:add_quality")
        elif key in config.DESTINATIONS:
            ids = [value] if key == "links_channel" else value
            names = []
            for i, dest in enumerate(ids):
                info = ui.tg("getChat", {"chat_id": dest})
                name = (info.get("result") or {}).get("title") or "Unavailable"
                names.append(f"{i + 1}. {name} ({dest})")
                row = [(f"Replace {i + 1}", f"pick:{i}")]
                if len(ids) > 1:
                    row.append((f"Remove {i + 1}", f"remove:{i}"))
                rows.append(row)
            body = "\n".join(names) or "Select a destination."
            if key == "processing":
                body += "\nThe first destination supplies the File Bots."
            if key != "links_channel" and len(ids) < 8:
                add("Add Destination", "pick:add")
        elif type(value) is bool:
            add("Disable" if value else "Enable", "toggle")
        else:
            if key in config.LIMITS:
                lo, hi, _ = config.LIMITS[key]
                body += f"\nAllowed range {lo}–{hi}."
            add("Edit", "input:edit")
            if key == "helpers":
                add("Add File Bot", "input:add_helper")
                pairs(
                    [(f"Remove {i + 1}", f"remove:{i}") for i in range(len(value))]
                    if len(value) > 1
                    else []
                )
        if key not in config.TEMPLATES:
            add("Reset to Default", "reset")
        add("Back", "group")
    elif page == "quality":
        i = state["index"]
        q = cfg["qualities"][i]
        title = "Quality " + q["key"] + "p"
        body = "\n".join(f"{label(k)} · {_describe(k, q[k]) or 'Automatic'}" for k in QUALITY_FIELDS)
        pairs([(label(k), "input:q_" + k) for k in QUALITY_FIELDS])
        move = []
        if i:
            move.append(("Move earlier", "move:-1"))
        if i + 1 < len(cfg["qualities"]):
            move.append(("Move later", "move:1"))
        if move:
            rows.append(move)
            add("Remove Quality", f"remove:{i}")
        add("Back", "field")
    elif page == "review":
        title = state.get("review_title", "Review changes")
        changes = [k for k in cfg if cfg[k] != state["saved"][k]]
        body = "\n".join(f"{label(k)} · {_describe(k, cfg[k])[:85]}" for k in changes)
        body = (body or "No change.") + "\n\n" + sequence(cfg)
        if changes:
            add("Confirm" if state.get("confirm") else "Save", "save")
        if key in config.TEMPLATES + config.STICKERS + config.PHOTOS and cfg[key]:
            add("Preview", "preview")
        add("Back", "discard")
    _panel(ui, uid, state, page, title, body, rows)


def _review(ui, uid, state, name="Review changes", confirm=False):
    cfg = state["draft"]
    config.validate(cfg, saved=state["saved"])
    sample = _sample(cfg)
    for q in cfg["qualities"]:
        artifacts = auto._caption_artifacts(sample, q)
        if cfg["video_caption"]:
            text, _ = change._replace_count(artifacts["change_caption"], artifacts["change_entities"], 1)
            config.require(
                auto._episode_number(text, cfg) == 1 and auto._quality(text, cfg) == q["key"],
                "Video captions need a detectable Episode and Quality for every source.",
            )
    if state.get("picker"):
        ui._dismiss_native_reply_keyboard(uid)
        state.pop("picker", None)
    state.update(review_title=name, confirm=confirm, back=state["screen"])
    _show(ui, uid, state, "review")


def _sample(cfg):
    return dict(
        auto_settings=cfg,
        first_episode=1,
        first_episode_display="01",
        parsed_details=dict(
            title="Example Series",
            season="01",
            season_display="01",
            episodes="12",
            is_movie=False,
            fields=[],
            synopsis="",
        ),
    )


def _preview(ui, uid, state):
    cfg, key = state["draft"], state["key"]
    if key in config.STICKERS:
        if state.get("preview"):
            return
        for item in cfg[key]:
            result = ui._content_tg(*config.extra_request(uid, item))
            config.require(result.get("ok"), "Item preview failed.")
            ui._track_transient(uid, result["result"]["message_id"])
        ids = []
        state["preview"] = True
    else:
        method, payload = "sendPhoto", {"chat_id": uid}
        if key in config.PHOTOS:
            payload["photo"] = cfg[key]
        else:
            a = auto._caption_artifacts(_sample(cfg), cfg["qualities"][0])
            t, e = {
                "season_heading": ("season_text", "season_entities"),
                "episode_heading": ("episode_text", "episode_entities"),
                "video_caption": ("change_caption", "change_entities"),
                "poster_caption": ("anime_text", "anime_entities"),
            }[key]
            text, entities = anime._replace_count_entities(a[t], a[e], 1)
            method = "sendMessage"
            payload.update(text=text, entities=entities)
            rows = (cfg[key] or {}).get("buttons", [])
            if key == "poster_caption":
                dummy = {q["key"]: "https://example.org/" + q["key"] for q in cfg["qualities"]}
                rows = config.button_rows(cfg, auto._caption_fake_buttons(), dummy) + rows
                if cfg["poster_photo"]:
                    method = "sendPhoto"
                    payload = dict(
                        chat_id=uid,
                        photo=cfg["poster_photo"],
                        caption=text,
                        caption_entities=entities,
                        show_caption_above_media=cfg["caption_above"],
                    )
            if rows:
                payload["reply_markup"] = {"inline_keyboard": rows}
        ids = preview.refresh(
            ui._content_tg, ui._delete_private_transient_ids, state.get("preview"), method, payload
        )
        config.require(ids, "Preview failed.")
        state["preview"] = dict(
            message_ids=ids, chat_id=uid, method=method, signature=preview.signature(method, payload)
        )
    for mid in ids:
        ui._track_transient(uid, mid)
    ui._set_session(uid, state)


def _prompt(ui, uid, state, mode):
    k = state.get("key")
    hint = "Send a new value."
    if k in config.TEMPLATES:
        hint = "Send or forward the formatted template with its placeholders. URL buttons are supported."
    if k in config.PHOTOS:
        hint = "Send the replacement as a Telegram photo."
    if k in config.STICKERS:
        hint = "Send one sticker, text, photo, video, GIF, audio, voice note, video note or file."
    if k in config.ALIASES or k == "helpers" or mode in ("q_aliases", "q_field_aliases"):
        hint = "Send a comma-separated list."
    if k in config.LIMITS:
        low, high, _ = config.LIMITS[k]
        hint = f"Send a whole number from {low} to {high}."
    hint = {
        "import": "Send the exported JSON document.",
        "detect": "Send a sample caption or filename.",
        "add_quality": "Send the resolution in pixels, e.g. 2160.",
        "add_helper": "Send a verified /anime helper username.",
        "q_helper": "Send a configured helper username or auto to balance automatically.",
    }.get(mode, hint)
    response = ui.tg("sendMessage", {"chat_id": uid, "text": hint})
    if response.get("ok"):
        state.update(waiting=mode, prompt_id=response["result"]["message_id"])
        ui._set_session(uid, state)


def _export(ui, uid):
    doc = config.load(auto._SETTINGS)
    response = change._telegram_http_post(
        change.API.format(ui.BOT_TOKEN) + "/sendDocument",
        data={"chat_id": uid},
        files={"document": ("auto-settings.json", io.BytesIO(config.export_data(doc)), "application/json")},
        timeout=(5, 45),
    ).json()
    config.require(response.get("ok"), "Backup upload failed.")


def _import(ui, msg, saved=None):
    file = msg.get("document") or {}
    limit = config.MAX_BYTES + 512
    config.require(
        file.get("file_id") and 0 < file.get("file_size", 0) <= limit, "Send a small JSON backup."
    )
    info = ui.tg("getFile", {"file_id": file["file_id"]})
    config.require(info.get("ok"), "Backup unavailable.")
    path = info["result"]["file_path"]
    with telegram_limits.get(
        ui._tg_session(),
        f"https://api.telegram.org/file/bot{ui.BOT_TOKEN}/{path}",
        stream=True,
        timeout=(5, 20),
        allow_redirects=False,
    ) as response:
        config.require(response.status_code == 200, "Backup download failed.")
        data = response.raw.read(limit + 1)
    return config.import_data(data, saved=saved)


def _act(ui, uid, state, action):
    op, _, arg = action.partition(":")
    cfg, k = state["draft"], state.get("key")
    if op == "parent":
        ui._clear_session(uid)
        return ui.settings_menu(uid, uid, state["mid"])
    if op == "input":
        return _prompt(ui, uid, state, arg)
    if op == "preview":
        return _preview(ui, uid, state)
    if op == "check":
        config.check_resources(ui.tg, cfg, saved=state["saved"])
        return ui.send(uid, "✨ Access verified.")
    if op == "export":
        return _export(ui, uid)
    if op == "pick":
        hint = ("Select the File Bot output channel" if k == "links_channel" else "Select a destination channel or group")
        _panel(ui, uid, state, "field", label(k),
               hint + ". You can also forward a post or send a chat link or ID.",
               [[("Back", "field:" + k)]])
        state.update(waiting="pick", picker=True, index=arg)
        for key in ("destination_request_ids", "request_ids", "request_id", "prompt_id"):
            state.pop(key, None)
        data = destination_picker.keyboard(state, confirm=False)
        result = destination_picker.open_keyboard(ui.tg, uid, data)
        if result.get("ok"):
            state["prompt_id"] = result["result"]["message_id"]
        else:
            ui.send(uid, "Could not open the picker. Forward a post or send a chat link or ID.")
        ui._set_session(uid, state)
        return
    if op == "save":
        config.check_resources(ui.tg, cfg, None if state["confirm"] else state["saved"], saved=state["saved"])
        config.save(auto._SETTINGS, uid, state["revision"], cfg)
        _open_with_parent(ui, uid, state)
        return ui.send(uid, "✨ Settings saved.")
    if op == "discard":
        state["draft"] = copy.deepcopy(state["saved"])
        return _show(ui, uid, state, "field" if k else state["back"])
    if op in {"reset_all", "restore"}:
        if op == "restore":
            history = config.load(auto._SETTINGS, editor=True)["history"]
            state["draft"] = copy.deepcopy(
                next(x["settings"] for x in history if x["revision"] == int(arg))
            )
        else:
            state["draft"] = config.defaults()
        return _review(ui, uid, state, "Restore revision " + arg if arg else "Reset all settings", True)
    if op == "raise" and k in config.STICKERS:
        i = int(arg)
        cfg[k].insert(i - 1, cfg[k].pop(i))
        return _review(ui, uid, state)
    if op in {"remove", "reset", "toggle", "move"}:
        if op == "remove":
            cfg[k].pop(int(arg))
        elif op == "reset":
            cfg[k] = config.defaults()[k]
        elif op == "toggle":
            cfg[k] = not cfg[k]
        else:
            i = state["index"]
            cfg[k].insert(i + int(arg), cfg[k].pop(i))
        return _review(ui, uid, state, confirm=op == "remove")
    if op in {"root", "group", "backup"}:
        state.pop("key", None)
    if op == "group" and arg:
        state["group"] = arg
    if op == "field" and arg:
        state["key"] = arg
    if op == "quality":
        state["index"] = int(arg)
    _show(ui, uid, state, op)


def _open_with_parent(ui, uid, state):
    doc = config.load(auto._SETTINGS)
    state.update(
        saved=doc["settings"],
        draft=copy.deepcopy(doc["settings"]),
        revision=doc["revision"],
        history=[x["revision"] for x in doc["history"]],
    )
    state.pop("key", None)
    state.pop("validation_error", None)
    _show(ui, uid, state, "root")


def callback(ui, cq):
    uid = (cq.get("from") or {}).get("id", 0)
    msg = cq.get("message") or {}
    if not _owner(ui, uid, msg.get("chat") or {}):
        return
    mid, data = msg.get("message_id"), cq["data"]
    if ui._active_panel_for_chat(uid) != (uid, mid):
        return
    try:
        if data == "as:open":
            if "BOT SETTINGS" not in str(msg.get("text") or "").upper():
                return
            return _open(ui, uid, mid)
        state = copy.deepcopy(ui._session(uid))
        if state.get("flow") != "auto_settings" or mid != state.get("mid") or data not in state["actions"]:
            return
        _act(ui, uid, state, state["actions"][data])
    except ValueError as exc:
        ui.send(uid, html.escape(str(exc)[:240]))
    except Exception:
        ui.send(uid, "Could not verify this operation. Reopen /auto_settings to check the saved revision.")


def _read_input(ui, uid, state, msg):
    cfg, k, mode = state["draft"], state.get("key"), state["waiting"]
    raw = msg.get("text") or msg.get("caption") or ""
    text = raw.strip()
    items = [x.strip().lstrip("@") for x in text.split(",") if x.strip()]
    if mode == "import":
        state["draft"] = _import(ui, msg, state["saved"])
        return _review(ui, uid, state, "Import settings", True)
    if mode == "detect":
        sample = text or (msg.get("document") or {}).get("file_name", "")
        q = auto._quality(sample, cfg)
        return ui.send(
            uid,
            html.escape(
                f"Season · {auto._season_number(sample, cfg)}"
                f"\nEpisode · {auto._episode_number(sample, cfg)}\nQuality · {q or 'Unknown'}"
            ),
        )
    if mode == "pick":
        shared = destination_picker.selection(ui.tg, uid, state, msg)
        config.require(
            destination_picker.selected_kind(state, shared.get("request_id")), "Use the current picker."
        )
        dest = int(shared["chat_id"])
        if k != "links_channel":
            valid, reason, _, _ = anime._validate_target(ui.tg, dest)
            config.require(valid, reason or "The bot needs posting access to this destination.")
        if k == "links_channel":
            config.require(destination_picker.selected_kind(state, shared.get("request_id")) == "channel", "Select a channel.")
            info = ui.tg("getChat", {"chat_id": dest})
            config.require(info.get("ok") and info["result"].get("type") == "channel", "Select an accessible channel.")
            cfg[k] = dest
        elif state["index"] == "add":
            cfg[k].append(dest)
        else:
            cfg[k][int(state["index"])] = dest
    elif k in config.TEMPLATES:
        entities = msg.get("entities" if msg.get("text") else "caption_entities") or []
        cfg[k] = dict(
            text=raw, entities=entities, buttons=(msg.get("reply_markup") or {}).get("inline_keyboard", [])
        )
        if msg.get("photo") and k == "poster_caption":
            cfg["poster_photo"] = change._cover_id(msg)
        elif any(msg.get(kind) for kind in ("photo", "video", "document", "animation", "audio", "sticker")):
            raise ValueError("Use formatted text or a poster caption with a photo.")
    elif k in config.PHOTOS:
        config.require(msg.get("photo"), "Send a Telegram photo.")
        cfg[k] = change._cover_id(msg)
    elif k in config.STICKERS:
        kind = next((name for name in config.EXTRA_MEDIA if msg.get(name)), "text")
        file_id = ""
        if kind == "photo":
            file_id = change._cover_id(msg)
        elif kind != "text":
            file_id = msg[kind]["file_id"]
        entities = msg.get("entities" if kind == "text" else "caption_entities") or []
        cfg[k].append(dict(kind=kind, file_id=file_id, text=raw, entities=entities))
    elif k == "qualities":
        if mode == "add_quality":
            cfg[k].append(config.quality_row(text.removesuffix("p")))
        else:
            field = mode[2:]
            value = items if field.endswith("aliases") else text
            if field == "helper":
                value = "" if text.lower() == "auto" else text.lstrip("@")
            cfg[k][state["index"]][field] = value
    elif k in config.ALIASES or k == "helpers":
        cfg[k] = cfg[k] + items if mode == "add_helper" else items
    elif k in config.LIMITS:
        config.require(text.isdecimal() and len(text) <= 6, "Send a whole number.")
        cfg[k] = int(text)
    else:
        cfg[k] = text
    _review(ui, uid, state)


def message(ui, msg, command):
    uid = (msg.get("from") or {}).get("id", 0)
    if not _owner(ui, uid, msg.get("chat") or {}):
        return
    try:
        if command == "/auto_settings":
            return _open(ui, uid)
        state = copy.deepcopy(ui._session(uid))
        if (
            state.get("flow") != "auto_settings"
            or not state.get("waiting")
            or ui._active_panel_for_chat(uid) != (uid, state["mid"])
            or msg.get("message_id", 0) <= state.get("prompt_id", 0)
        ):
            return
        ui._track_transient(uid, msg["message_id"])
        _read_input(ui, uid, state, msg)
    except ValueError as exc:
        ui.send(uid, html.escape(str(exc)[:240]))
    except Exception:
        ui.send(uid, "Settings are unavailable. Verify storage and access, then try again.")
