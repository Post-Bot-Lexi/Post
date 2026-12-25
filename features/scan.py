"""Forwarded-message Telegram username scanner and safe in-place replacement."""
import copy
import html
import re
from core import telegram_limits
import threading
import time

_LOCK = threading.RLock()
_STATES = {}
_TTL = 24 * 60 * 60
_URL_RE = re.compile(r"(?i)((?:https?://)?(?:t\.me|telegram\.me)/)([A-Za-z0-9_]{5,})(?=[/?#\s]|$)")
_TG_RE = re.compile(r"(?i)(tg://resolve\?[^#\s]*?\bdomain=)([A-Za-z0-9_]{5,})")


_SOURCE_MARKUP_LOOKUP = None

_STORAGE = None
_RETRY_LIMIT = 3
_RETRY_DELAY = 20


def set_storage(db):
    """Attach MongoDB collection and restore unfinished admin scans after restart."""
    global _STORAGE
    _STORAGE = db["scan_tasks"] if db is not None else None
    if _STORAGE is None:
        return
    # Migrate unfinished tasks created by the former feature name.
    try:
        legacy_storage = db["scam_tasks"]
        for legacy_doc in legacy_storage.find({}):
            legacy_doc = dict(legacy_doc)
            legacy_uid = int(legacy_doc.get("uid") or 0)
            if legacy_uid:
                legacy_doc.pop("_id", None)
                legacy_doc["uid"] = legacy_uid
                _STORAGE.update_one({"uid": legacy_uid}, {"$setOnInsert": legacy_doc}, upsert=True)
    except Exception as exc:
        print(f"SCAN LEGACY TASK MIGRATION ERROR: {exc}", flush=True)
    _STORAGE.create_index("uid", unique=True, name="uniq_scan_task_uid")
    now = time.time()
    for doc in _STORAGE.find({"expires_at": {"$gt": now}, "step": {"$nin": ["cleared", "cancelled"]}}):
        uid = int(doc.get("uid") or 0)
        if uid:
            doc.pop("_id", None)
            doc.pop("uid", None)
            with _LOCK:
                _STATES[uid] = doc
            if doc.get("step") in {"done", "applying"} and any(r.get("failed") for r in (doc.get("records") or [])) and int(doc.get("retry_round") or 0) < _RETRY_LIMIT:
                remaining = max(0.0, float(doc.get("next_retry_at") or now) - now)
                marker = (doc.get("created_at"), doc.get("next_retry_at"))
                timer = threading.Timer(remaining, _retry_failed,
                                        args=(uid, int(doc.get("retry_round") or 0) + 1, marker))
                timer.daemon = True
                timer.start()


def _persist(uid, state=None):
    if _STORAGE is None:
        return False
    try:
        snapshot = copy.deepcopy(state if state is not None else _state(uid))
        if not snapshot:
            _STORAGE.delete_one({"uid": int(uid)})
            return True
        snapshot["uid"] = int(uid)
        snapshot["expires_at"] = float(snapshot.get("created_at", time.time())) + _TTL
        _STORAGE.replace_one({"uid": int(uid)}, snapshot, upsert=True)
        return True
    except Exception as exc:
        print(f"SCAN STATE PERSIST ERROR uid={uid}: {exc}", flush=True)
        return False


def _schedule_retry(uid, retry_number, delay=None):
    state = _state(uid) or {}
    marker = (state.get("created_at"), state.get("next_retry_at"))
    timer = threading.Timer(max(_RETRY_DELAY, float(delay or _RETRY_DELAY)), _retry_failed,
                            args=(int(uid), int(retry_number), marker))
    timer.daemon = True
    timer.start()


def _chat_label(chat):
    title = chat.get("title") or chat.get("first_name") or chat.get("username") or "Unknown chat"
    username = str(chat.get("username") or "").strip()
    return html.escape(str(title)) + (f" (@{html.escape(username)})" if username else "")


def set_source_markup_lookup(callback):
    global _SOURCE_MARKUP_LOOKUP
    _SOURCE_MARKUP_LOOKUP = callback


def _small_caps(value):
    table = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ")
    return str(value).translate(table)


def _send(tg, uid, text, rows=None, html_mode=False):
    payload = {"chat_id": int(uid), "text": text}
    if html_mode:
        payload["parse_mode"] = "HTML"
    if rows is not None:
        payload["reply_markup"] = {"inline_keyboard": rows}
    return tg("sendMessage", payload)


def _delete(tg, uid, mid):
    if mid:
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": int(mid)})
        except Exception:
            pass


def _state(uid):
    now = time.time()
    with _LOCK:
        state = _STATES.get(int(uid))
        if state and now - float(state.get("created_at", now)) >= _TTL:
            _STATES.pop(int(uid), None)
            state = None
        return state


def has_active_state(uid):
    return _state(uid) is not None


def _new_state(uid):
    state = {"step": "collect", "created_at": time.time(), "records": [],
             "usernames": [], "mapping": {}, "reports": [], "bot_messages": []}
    with _LOCK:
        _STATES[int(uid)] = state
    timer = threading.Timer(_TTL, _expire, args=(int(uid), state["created_at"]))
    timer.daemon = True
    timer.start()
    _persist(uid, state)
    return state


def _expire(uid, created):
    with _LOCK:
        state = _STATES.get(uid)
        if state and state.get("created_at") == created:
            _STATES.pop(uid, None)


def _source(msg):
    origin = msg.get("forward_origin") or {}
    kind = origin.get("type")
    if kind == "channel":
        chat = origin.get("chat") or {}
        return chat.get("id"), origin.get("message_id"), chat
    if kind == "chat":
        chat = origin.get("sender_chat") or {}
        return chat.get("id"), origin.get("message_id"), chat
    if kind in {"user", "hidden_user"}:
        return None, origin.get("message_id"), {}
    legacy = msg.get("forward_from_chat") or {}
    return legacy.get("id"), msg.get("forward_from_message_id"), legacy


def _url_replacements(value, mapping):
    value = str(value or "")
    for pattern in (_URL_RE, _TG_RE):
        value = pattern.sub(lambda m: m.group(1) + mapping.get(m.group(2).lower(), m.group(2)), value)
    return value


def _utf16_len(value):
    return len(str(value).encode("utf-16-le")) // 2


def _rewrite_text(value, entities, mapping):
    old = str(value or "")
    matches = []
    for pattern in (_URL_RE, _TG_RE):
        for match in pattern.finditer(old):
            replacement = mapping.get(match.group(2).lower())
            if replacement:
                matches.append((match.start(2), match.end(2), replacement))
    matches.sort()
    if not matches:
        copied = copy.deepcopy(entities or [])
        entity_changed = False
        for entity in copied:
            if entity.get("type") == "text_link" and entity.get("url"):
                new_url = _url_replacements(entity["url"], mapping)
                entity_changed = entity_changed or new_url != entity["url"]
                entity["url"] = new_url
        return old, copied, entity_changed
    chunks = []
    cursor = 0
    for start, end, replacement in matches:
        if start < cursor:
            continue
        chunks.extend((old[cursor:start], replacement))
        cursor = end
    chunks.append(old[cursor:])
    new = "".join(chunks)

    def remap(offset):
        delta = 0
        for start, end, replacement in matches:
            a, b = _utf16_len(old[:start]), _utf16_len(old[:end])
            c = _utf16_len(replacement)
            if offset >= b:
                delta += c - (b - a)
            elif offset > a:
                return a + delta + c
            else:
                break
        return offset + delta

    copied = copy.deepcopy(entities or [])
    for entity in copied:
        start = int(entity.get("offset") or 0)
        end = start + int(entity.get("length") or 0)
        new_start, new_end = remap(start), remap(end)
        entity["offset"] = new_start
        entity["length"] = max(0, new_end - new_start)
        if entity.get("type") == "text_link" and entity.get("url"):
            entity["url"] = _url_replacements(entity["url"], mapping)
    return new, copied, True


def _link_stats(msg):
    values = [msg.get("text") or "", msg.get("caption") or ""]
    values.extend(
        entity.get("url") or ""
        for entity in (msg.get("entities") or msg.get("caption_entities") or [])
        if entity.get("type") == "text_link"
    )
    for row in (msg.get("reply_markup") or {}).get("inline_keyboard") or []:
        values.extend(button.get("url") or "" for button in row)
    tme = sum(len(_URL_RE.findall(str(value))) for value in values)
    tg_resolve = sum(len(_TG_RE.findall(str(value))) for value in values)
    return {"t.me": tme, "tg://resolve": tg_resolve, "total": tme + tg_resolve}


def _scan_record(msg):
    found = set()
    text = msg.get("text")
    caption = msg.get("caption")
    entities = msg.get("entities") or msg.get("caption_entities") or []
    for entity in entities:
        url = entity.get("url") if entity.get("type") == "text_link" else None
        if url:
            for pattern in (_URL_RE, _TG_RE):
                found.update(m.group(2).lower() for m in pattern.finditer(url))
    for value in (text, caption):
        if value:
            for pattern in (_URL_RE, _TG_RE):
                found.update(m.group(2).lower() for m in pattern.finditer(value))
    markup = msg.get("reply_markup") or {}
    for row in markup.get("inline_keyboard") or []:
        for button in row:
            url = button.get("url")
            if url:
                for pattern in (_URL_RE, _TG_RE):
                    found.update(m.group(2).lower() for m in pattern.finditer(str(url)))
    return sorted(found)


def _rewrite_markup(markup, mapping):
    if not isinstance(markup, dict):
        return None, False
    out = copy.deepcopy(markup)
    changed = False
    for row in out.get("inline_keyboard") or []:
        for button in row:
            if button.get("url"):
                new = _url_replacements(button["url"], mapping)
                if new != button["url"]:
                    button["url"] = new
                    changed = True
    return out, changed


def _edited_payload(msg, mapping, source_chat, source_mid):
    payload = {"chat_id": int(source_chat), "message_id": int(source_mid)}
    markup, markup_changed = _rewrite_markup(msg.get("reply_markup"), mapping)
    if msg.get("text") is not None:
        text, entities, changed = _rewrite_text(msg.get("text"), msg.get("entities") or [], mapping)
        if changed:
            payload.update({"text": text, "entities": entities})
            if msg.get("reply_markup") is not None:
                payload["reply_markup"] = markup
            return "editMessageText", payload, True
    elif msg.get("caption") is not None:
        caption, entities, changed = _rewrite_text(msg.get("caption"), msg.get("caption_entities") or [], mapping)
        if changed:
            payload.update({"caption": caption, "caption_entities": entities})
            if msg.get("reply_markup") is not None:
                payload["reply_markup"] = markup
            return "editMessageCaption", payload, True
    if markup_changed:
        payload["reply_markup"] = markup
        return "editMessageReplyMarkup", payload, True
    return None, None, False


def _original_payload(msg, source_chat, source_mid):
    payload = {"chat_id": int(source_chat), "message_id": int(source_mid)}
    markup = msg.get("reply_markup")
    if msg.get("text") is not None:
        payload.update({"text": msg.get("text"), "entities": msg.get("entities") or []})
        method = "editMessageText"
    elif msg.get("caption") is not None:
        payload.update({"caption": msg.get("caption"), "caption_entities": msg.get("caption_entities") or []})
        method = "editMessageCaption"
    else:
        method = "editMessageReplyMarkup"
    if markup is not None:
        payload["reply_markup"] = markup
    return method, payload


def _can_edit(tg, source_chat):
    info = tg("getChat", {"chat_id": int(source_chat)})
    if not info.get("ok"):
        return False, str(info.get("description") or "Source chat unavailable")
    chat = info.get("result") or {}
    if chat.get("type") != "channel":
        return False, "Only channel posts can be edited in place. Other users' group messages are not editable by bots."
    me = tg("getMe", {})
    bot_id = int(((me.get("result") or {}).get("id") or 0))
    if not bot_id:
        return False, "Could not verify bot identity"
    member = tg("getChatMember", {"chat_id": int(source_chat), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Could not verify channel permissions")
    result = member.get("result") or {}
    if result.get("status") not in {"creator", "administrator"}:
        return False, "Bot is not a channel administrator"
    if result.get("status") != "creator" and result.get("can_edit_messages") is False:
        return False, "Bot needs Edit Messages permission"
    return True, ""


def _scan_done(tg, uid, state):
    grouped = {}
    for record in state["records"]:
        chat_id = record.get("source_chat")
        key = str(chat_id or "unknown")
        grouped.setdefault(key, []).append(record)
    report_lines = []
    usernames = set()
    for key, records in grouped.items():
        names = set()
        for record in records:
            names.update(record.get("found") or [])
        usernames.update(names)
        first = records[0]
        chat = first.get("source_chat_info") or {}
        title = chat.get("title") or chat.get("username") or ("Chat " + key)
        public = (" @" + str(chat.get("username"))) if chat.get("username") else ""
        stats = {"t.me": 0, "tg://resolve": 0, "total": 0}
        for record in records:
            for kind, count in (record.get("link_stats") or {}).items():
                stats[kind] = stats.get(kind, 0) + int(count or 0)
        names_text = ", ".join("@" + name for name in sorted(names)) or "none"
        report_lines.append(f"• {_chat_label(chat)}: {len(records)} messages, {stats['total']} links (t.me: {stats['t.me']}, tg://resolve: {stats['tg://resolve']}), usernames: {html.escape(names_text)}")
    state["usernames"] = sorted(usernames)
    state["step"] = "mapping"
    if not state["records"]:
        _send(tg, uid, "No forwarded messages received. Start /replace_links and forward messages first.")
        return
    if not usernames:
        _send(tg, uid, "SCAN COMPLETE\n\nNo Telegram usernames were found in the forwarded messages.\n\nForward more messages with /replace_links to scan another batch.")
        state["step"] = "done"
        _persist(uid, state)
        return
    rows = []
    for i in range(0, len(state["usernames"]), 2):
        row = []
        for index in range(i, min(i + 2, len(state["usernames"]))):
            name = state["usernames"][index]
            row.append({"text": _small_caps("@" + name), "callback_data": f"scan:user:{index}"})
        rows.append(row)
    state["reports"] = report_lines
    _send(tg, uid, "<i>Scan complete. Select a username to set its replacement. Same username uses one shared mapping across all forwarded chats.</i>\n\n" + "\n".join(report_lines), rows, True)


def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
    if command == "/replace_links":
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            if chat.get("type") == "private":
                _send(tg, uid, "Only configured admins can use /replace_links.")
            return True
        _new_state(uid)
        _send(tg, uid, "<i>Forward all messages from the selected chats here. Use normal Forward (not Copy). You can forward multiple messages together. When finished, send /done. Only source channel posts with an editable source ID can be changed; other messages will appear in the report.</i>", None, True)
        return True

    state = _state(uid)
    if not state:
        return False
    if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
        return False
    if command == "/cancel":
        _delete(tg, uid, mid)
        with _LOCK:
            _STATES.pop(uid, None)
        if _STORAGE is not None:
            _STORAGE.delete_one({"uid": int(uid)})
        _send(tg, uid, "Scan cancelled. Temporary data cleared.")
        return True
    if command == "/done" and state.get("step") == "collect":
        _delete(tg, uid, mid)
        _scan_done(tg, uid, state)
        _persist(uid, state)
        return True
    if state.get("step") == "replace":
        replacement = text.strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", replacement):
            _send(tg, uid, "Send a valid Telegram username (5–32 letters, numbers or underscores).")
            _delete(tg, uid, mid)
            return True
        original = state["usernames"][int(state["selected"])]
        state["mapping"][original.lower()] = replacement
        state["step"] = "mapping"
        _persist(uid, state)
        _delete(tg, uid, mid)
        _mapping_prompt(tg, uid, state)
        return True
    if state.get("step") == "collect":
        source_chat, source_mid, source_info = _source(msg)
        origin = msg.get("forward_origin") or {}
        is_forward = bool(origin or msg.get("forward_from_chat") or msg.get("forward_sender_name") or msg.get("is_automatic_forward"))
        if not is_forward:
            _send(tg, uid, "Please use Telegram's Forward option. Copy/paste messages cannot be used as a source.")
            _delete(tg, uid, mid)
            return True
        if source_chat and source_mid and not msg.get("reply_markup") and _SOURCE_MARKUP_LOOKUP:
            try:
                cached_markup = _SOURCE_MARKUP_LOOKUP(source_chat, source_mid)
                if isinstance(cached_markup, dict):
                    msg = copy.deepcopy(msg)
                    msg["reply_markup"] = cached_markup
            except Exception:
                pass
        found = _scan_record(msg)
        chat_cache = state.setdefault("chat_cache", {})
        cache_key = str(source_chat or "")
        if source_chat and cache_key not in chat_cache:
            chat_result = tg("getChat", {"chat_id": int(source_chat)})
            chat_cache[cache_key] = (chat_result.get("result") or source_info or {}) if chat_result.get("ok") else (source_info or {})
        source_info = chat_cache.get(cache_key, source_info or {}) if source_chat else (source_info or {})
        record = {"source_chat": int(source_chat) if source_chat else None, "source_mid": int(source_mid) if source_mid else None,
                  "forward_mid": mid, "source_chat_info": source_info, "message": copy.deepcopy(msg), "found": found,
                  "link_stats": _link_stats(msg), "edited": False, "edit_method": None}
        identity = (record["source_chat"], record["source_mid"] or ("forward", mid))
        if not any((r["source_chat"], r["source_mid"] or ("forward", r.get("forward_mid"))) == identity for r in state["records"]):
            state["records"].append(record)
        persisted = _persist(uid, state)
        # The forwarded DM copy is no longer needed once its complete source
        # record is retained. Keep it only when durable storage failed.
        if persisted:
            _delete(tg, uid, mid)
        else:
            _send(tg, uid, "The scan record is active in memory, but database saving failed. This forwarded input was kept.")
        return True
    return False


def _mapping_prompt(tg, uid, state):
    rows = []
    for i in range(0, len(state["usernames"]), 2):
        row = []
        for index in range(i, min(i + 2, len(state["usernames"]))):
            name = state["usernames"][index]
            replacement = state["mapping"].get(name.lower())
            label = "@" + name + (" → @" + replacement if replacement else "")
            row.append({"text": _small_caps(label), "callback_data": f"scan:user:{index}"})
        rows.append(row)
    if state["mapping"]:
        rows.append([{"text": _small_caps("Confirm replacements"), "callback_data": "scan:confirm"}])
    rows.append([{"text": _small_caps("Revert all changes"), "callback_data": "scan:revert"}])
    rows.append([{"text": _small_caps("All okay clear now"), "callback_data": "scan:clear"}])
    _send(tg, uid, "<i>Tap a username to set or change its replacement. Unmapped usernames will be skipped.</i>\n\nMapped: " + str(len(state["mapping"])) + " / " + str(len(state["usernames"])), rows, True)


def _apply(tg, uid, state, retry_only=False):
    mapping = state.get("mapping") or {}
    if not mapping:
        _send(tg, uid, "Set at least one replacement first.")
        return
    changed = 0
    failed = []
    permission_cache = {}
    for record in state["records"]:
        if record.get("edited") or (retry_only and not record.get("failed")):
            continue
        if not record.get("source_chat") or not record.get("source_mid"):
            if record.get("found"):
                record["failed"] = True
                record["last_error"] = "Telegram hid the source chat/message ID; the original message cannot be edited."
                failed.append(record)
            continue
        method, payload, should_edit = _edited_payload(record["message"], mapping, record["source_chat"], record["source_mid"])
        if not should_edit:
            record["failed"] = False
            continue
        permission_key = str(record["source_chat"])
        if permission_key not in permission_cache:
            permission_cache[permission_key] = _can_edit(tg, record["source_chat"])
        allowed, reason = permission_cache[permission_key]
        result = {"ok": False, "description": reason} if not allowed else telegram_limits.call(tg, method, payload)
        description = str(result.get("description") or "")
        if result.get("ok") or "message is not modified" in description.lower():
            record["edited"] = True
            record["failed"] = False
            record["edit_method"] = method
            record["last_error"] = ""
            record.pop("retry_after", None)
            changed += 1
        else:
            record["failed"] = True
            record["last_error"] = description or "Edit failed"
            record["retry_after"] = int(((result.get("parameters") or {}).get("retry_after") or 0))
            record["retry_attempts"] = int(record.get("retry_attempts") or 0)
            failed.append(record)
    state["step"] = "done"
    state["retry_round"] = int(state.get("retry_round") or 0)
    state["last_report"] = {"changed": int((state.get("last_report") or {}).get("changed", 0)) + changed,
                            "failed": [_failure_line(r) for r in failed]}
    _persist(uid, state)
    _send_report(tg, uid, state, changed_now=changed)


def _failure_line(record):
    chat = record.get("source_chat_info") or {}
    label = _chat_label(chat)
    return f"{label} | {record.get('source_chat') or 'unknown'}:{record.get('source_mid') or '?'} — {record.get('last_error') or 'Edit failed'}"


def _send_report(tg, uid, state, changed_now=0):
    failed = [r for r in state.get("records", []) if r.get("failed") and not r.get("edited")]
    body = (f"REPLACEMENT REPORT\n\nUpdated this run: {changed_now}\n"
            f"Failed / not editable: {len(failed)}\nAutomatic retries: {min(int(state.get('retry_round') or 0), _RETRY_LIMIT)}/{_RETRY_LIMIT}")
    if failed:
        body += "\n\n" + "\n".join("• " + html.escape(_failure_line(r)[:350]) for r in failed[:25])
    rows = []
    if failed and int(state.get("retry_round") or 0) >= _RETRY_LIMIT:
        rows.append([{"text": _small_caps("Retry Failed"), "callback_data": "scan:retry"}])
    rows.extend([[{"text": _small_caps("Complete reports"), "callback_data": "scan:report"}],
                 [{"text": _small_caps("Revert all changes"), "callback_data": "scan:revert"}],
                 [{"text": _small_caps("All okay clear now"), "callback_data": "scan:clear"}]])
    _send(tg, uid, body, rows)
    if failed and int(state.get("retry_round") or 0) < _RETRY_LIMIT:
        wait_seconds = max([_RETRY_DELAY] + [int(r.get("retry_after") or 0) for r in failed])
        state["next_retry_at"] = time.time() + wait_seconds
        _persist(uid, state)
        _schedule_retry(uid, int(state.get("retry_round") or 0) + 1, wait_seconds)
    else:
        state.pop("next_retry_at", None)
        _persist(uid, state)


def _retry_failed(uid, retry_number, marker=None):
    state = _state(uid)
    if state and marker and marker != (state.get("created_at"), state.get("next_retry_at")):
        return
    if not state or state.get("step") not in {"done", "applying"}:
        return
    if retry_number > _RETRY_LIMIT or int(state.get("retry_round") or 0) >= _RETRY_LIMIT:
        return
    state["step"] = "applying"
    state.pop("next_retry_at", None)
    state["retry_round"] = retry_number
    _persist(uid, state)
    try:
        # Runtime Telegram transport is injected by bot.py; retry callback is set there.
        if _RETRY_TG is None:
            state["step"] = "done"
            _persist(uid, state)
            return
        _apply(_RETRY_TG, uid, state, retry_only=True)
    except Exception as exc:
        print(f"SCAN AUTO RETRY ERROR uid={uid}: {exc}", flush=True)
        state["step"] = "done"
        _persist(uid, state)


_RETRY_TG = None


def set_retry_transport(tg):
    global _RETRY_TG
    _RETRY_TG = tg

def handle_callback(cq, tg, is_admin, admin_ids):
    uid = int((cq.get("from") or {}).get("id") or 0)
    data = str(cq.get("data") or "")
    if not (data.startswith("scan:") or data.startswith("scam:")):
        return False
    if uid not in admin_ids or not is_admin(uid):
        return True
    state = _state(uid)
    if not state:
        _send(tg, uid, "This scan has expired. Start again with /replace_links.")
        return True
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    if action == "retry":
        state["retry_round"] = 0
        _persist(uid, state)
        _apply(tg, uid, state, retry_only=True)
    elif action == "user" and len(parts) == 3:
        try:
            index = int(parts[2])
            name = state["usernames"][index]
        except Exception:
            return True
        state["selected"] = index
        state["step"] = "replace"
        _persist(uid, state)
        _send(tg, uid, f"<i>Send the new username for @{html.escape(name)}. Send only the username, with or without @.</i>", None, True)
    elif action == "confirm":
        _apply(tg, uid, state)
    elif action == "revert":
        state["step"] = "mapping"
        state.pop("next_retry_at", None)
        _persist(uid, state)
        restored = 0
        failed = []
        for record in state["records"]:
            if not record.get("edited"):
                continue
            method, payload = _original_payload(record["message"], record["source_chat"], record["source_mid"])
            result = tg(method, payload)
            if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
                restored += 1
                record["edited"] = False
            else:
                failed.append(str(record["source_chat"]) + ":" + str(record["source_mid"]) + " — " + str(result.get("description") or "revert failed"))
        _persist(uid, state)
        _send(tg, uid, f"REVERT REPORT\n\nRestored: {restored}\nFailed: {len(failed)}" + ("\n\n" + "\n".join(failed[:20]) if failed else ""))
        _mapping_prompt(tg, uid, state)
    elif action == "report":
        report = state.get("last_report") or {}
        lines = ["Chat scan summary:", *(state.get("reports") or []),
                 "", "Updated messages: " + str(report.get("changed", 0)),
                 "Failed messages: " + str(len(report.get("failed") or []))]
        _send(tg, uid, "\n".join(lines))
    elif action == "clear":
        with _LOCK:
            _STATES.pop(uid, None)
        if _STORAGE is not None:
            _STORAGE.delete_one({"uid": int(uid)})
        _send(tg, uid, "All temporary scan data cleared.")
    return True
