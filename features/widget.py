"""Private, standalone HTML widgets for the Post menu."""
import json
import zlib

from core import telegram_limits

MAX_HTML_BYTES = 32768


def validate_html(source):
    if not isinstance(source, str) or not source.strip():
        raise ValueError("Send non-empty widget HTML.")
    raw = source.encode("utf-8")
    if len(raw) > MAX_HTML_BYTES or len(zlib.compress(raw, 9)) > 4096:
        raise ValueError("Widget HTML exceeds 32,768 bytes or 4,096 compressed bytes.")
    return source


def build_payload(chat_id, html, *, allow_queries=False, public_data=None, chat_data=None,
                  caption=None, width=None, height=None):
    if int(chat_id) <= 0:
        raise ValueError("Widgets require a private chat.")
    payload = {"chat_id": int(chat_id), "html": validate_html(html), "allow_queries": bool(allow_queries)}
    for key, value in (("public_data", public_data), ("chat_data", chat_data)):
        if value is not None:
            if len(value.encode("utf-8")) > 1024:
                raise ValueError(f"{key} exceeds 1,024 bytes.")
            payload[key] = value
    if caption:
        if len(caption) > 1024:
            raise ValueError("Widget caption exceeds 1,024 characters.")
        payload["caption"] = caption
    for key, value in (("width", width), ("height", height)):
        if value is not None:
            payload[key] = int(value)
    return payload


def read_input(msg, tg, session, token):
    if msg.get("text"):
        return msg["text"]
    doc = msg.get("document") or {}
    if not str(doc.get("file_name", "")).lower().endswith((".html", ".htm")) or not doc.get("file_id"):
        raise ValueError("Send HTML as text or a UTF-8 .html file.")
    if int(doc.get("file_size") or 0) > MAX_HTML_BYTES:
        raise ValueError("HTML file exceeds 32,768 bytes.")
    info = tg("getFile", {"file_id": doc["file_id"]})
    path = (info.get("result") or {}).get("file_path")
    if not info.get("ok") or not path:
        raise ValueError("Could not retrieve this file from Telegram.")
    with telegram_limits.get(session, f"https://api.telegram.org/file/bot{token}/{path}",
                     timeout=(4, 15), stream=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(4096):
            data.extend(chunk)
            if len(data) > MAX_HTML_BYTES:
                raise ValueError("HTML file exceeds 32,768 bytes.")
    return data.decode("utf-8-sig")


def answer(query, tg, owner):
    """Acknowledge widget data only. Never treat a script's data as a command."""
    actor = int((query.get("from") or {}).get("id") or 0)
    if not query.get("id") or not owner(actor):
        return
    return tg("answerWidgetQuery", {"widget_query_id": query["id"],
                                    "data": json.dumps({"ok": True, "data": query.get("data", "")})})
