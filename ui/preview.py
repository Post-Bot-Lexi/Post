"""Apply the smallest possible change to a Telegram post preview."""
import json

FIELDS = {"sendPhoto": "photo", "sendVideo": "video", "sendAudio": "audio",
          "sendDocument": "document", "sendAnimation": "animation", "sendVoice": "voice"}
TEXT = {"sendMessage", "sendRichMessage"}


def signature(method, data):
    return json.dumps({"method": method, "data": data}, sort_keys=True,
                      ensure_ascii=False, default=str, separators=(",", ":"))


def parts(method, data):
    if method == "sendMediaSequence":
        for item in data["items"]:
            name = item["method"]
            payload = {k: v for k, v in item.items() if k not in {"media", "method"}}
            yield name, dict(payload, chat_id=data["chat_id"], **{FIELDS[name]: item["media"]})
    elif method == "sendMediaGroup":
        for item in data["media"]:
            field = item["type"]
            payload = {k: v for k, v in item.items() if k not in {"media", "type"}}
            yield "send" + field.title(), dict(payload, chat_id=data["chat_id"], **{field: item["media"]})
    else:
        yield method, data


def _edit(old, new, mid):
    previous, original = old
    method, payload = new
    req = {"chat_id": payload["chat_id"], "message_id": mid,
           "reply_markup": payload.get("reply_markup") or {"inline_keyboard": []}}
    # A mode switch must not re-fetch embedded media or reparse the post body.
    if previous == method and original and method == "sendRichMessage":
        if original.get("rich_message") == payload.get("rich_message"):
            return "editMessageReplyMarkup", req
    if method in TEXT and previous in TEXT and method != previous:
        return None
    if method in TEXT:
        if previous not in TEXT:
            return None
        return "editMessageText", {**payload, **req}
    field = FIELDS[method]
    same_file = previous == method and original.get(field) == payload.get(field)
    if same_file and original.get("cover") == payload.get("cover"):
        for key in ("caption_entities", "parse_mode", "show_caption_above_media"):
            if key in payload:
                req[key] = payload[key]
        return "editMessageCaption", dict(req, caption=payload.get("caption", ""))
    if "sendVoice" in {method, previous}:
        return None
    media = {k: v for k, v in payload.items() if k not in {"reply_markup", "chat_id", field}}
    req["media"] = dict(media, type=field, media=payload[field])
    return "editMessageMedia", req


def refresh(tg, delete, record, method, data):
    """Return the new IDs, or None on failure. Keep previous IDs on transient errors."""
    chat = data["chat_id"]
    record = record or {}
    ids = record.get("message_ids") or ([record["message_id"]] if record.get("message_id") else [])
    previous = record.get("method")
    entries = list(parts(method, data))
    old = {}
    if record.get("signature"):
        try:
            old = json.loads(record["signature"])["data"]
        except (KeyError, ValueError, TypeError):
            pass
    album = "sendMediaGroup"
    reusable = (ids and record.get("chat_id") == chat and
                (method == album) == (previous == album) and
                (method != album or len(ids) == len(entries)))
    kept = []
    if reusable:
        originals = list(parts(previous, old)) if old else [(previous, {})] * len(ids)
        for mid, before, after in zip(ids, originals, entries):
            if before != after:
                change = _edit(before, after, mid)
                if not change:
                    break
                result = tg(*change)
                error = str(result.get("description", "")).lower().replace("_", " ")
                if not result.get("ok") and "message is not modified" not in error and "message not modified" not in error:
                    if method == "sendRichMessage" and (result.get("error_code") == 400 or "bad request" in error):
                        break
                    if any(x in error for x in ("message to edit not found", "message can't be edited",
                                                "message id invalid", "message can't be changed",
                                                "there is no text in the message to edit")):
                        break
                    return None
            kept.append(mid)
    if method == album and len(kept) != len(entries):
        kept = []
        result = tg(method, data)
        if not result.get("ok"):
            return None
        sent = [int(msg["message_id"]) for msg in result["result"]]
        if len(sent) != len(entries):
            delete(chat, sent)
            return None
    else:
        sent = []
        for name, payload in entries[len(kept):]:
            result = tg(name, payload)
            mid = (result.get("result") or {}).get("message_id") if result.get("ok") else None
            if not mid:
                if sent:
                    delete(chat, sent)
                return None
            sent.append(int(mid))
    stale = ids[len(kept):]
    if stale:
        delete(record["chat_id"], stale)
    return kept + sent
