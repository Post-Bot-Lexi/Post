"""Render saved Telegram text entities over literal source values."""
import re
import unicodedata

KEYS = ("name", "season", "episode", "audio", "quality", "divider", "branding")
TOKEN = re.compile(r"\{ong_([a-zA-Z0-9_]+)\}")
_SMALL = str.maketrans("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡʏᴢғ", "abcdefghijklmnopqrstuvwyzf")
_LABELS = {"season":"season", "episode":"episode", "audio":"audio", "audio track":"audio",
           "quality":"quality", "presented by":"branding", "powered by":"branding",
           "branding":"branding", "title":"name", "anime name":"name", "name":"name"}


def fields(text):
    values = {}
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        if len(raw) >= 3 and re.fullmatch(r"[-=_─━═⎯—–•⋆┅┄┈┉~・\s]+", raw):
            values.setdefault("divider", raw)
            continue
        line = raw.lstrip(" •‣➥◉▪➤▸➜►»●✓◆◇★✦❖")
        parts = re.split(r"[:：]|\s+[-–—]\s+", line, maxsplit=1)
        label = unicodedata.normalize("NFKC", parts[0]).casefold().translate(_SMALL)
        label = " ".join(label.rstrip(" '’").split())
        key = _LABELS.get(label)
        if key and len(parts) == 2:
            if parts[1].strip():
                values[key] = parts[1].strip()
        elif "name" not in values and line:
            values["name"] = line
    return values


def validate(text):
    if not text.strip() or len(text) > 1024:
        raise ValueError("Send a non-empty caption format up to 1024 characters.")
    if "{ong_" in TOKEN.sub("", text) or any(m[1] not in KEYS for m in TOKEN.finditer(text)):
        raise ValueError("Unknown variable. Use " + ", ".join("{ong_" + k + "}" for k in KEYS))


def _size(text):
    return len(text.encode("utf-16-le")) // 2


def render(template, source):
    text = template["text"]
    validate(text)
    values = fields(source.get("caption") or source.get("text") or "")
    edits, pieces, cursor = [], [], 0
    for match in TOKEN.finditer(text):
        if not values.get(match[1]):
            raise ValueError("Missing " + match[0] + ". Send a corrected post or change /ong_settings.")
        value = values[match[1]]
        pieces.extend((text[cursor:match.start()], value))
        edits.append((_size(text[:match.start()]), _size(text[:match.end()]), _size(value)))
        cursor = match.end()
    caption = "".join(pieces) + text[cursor:]
    if len(caption) > 1024:
        raise ValueError("Formatted photo caption exceeds 1024 characters. Shorten the format in /ong_settings.")

    def position(offset, end=False):
        delta = 0
        for left, right, length in edits:
            if offset <= left:
                break
            if offset < right:
                return left + delta + (length if end else 0)
            delta += length - (right - left)
        return offset + delta

    entities = []
    for item in template.get("entities") or []:
        left = position(item["offset"])
        right = position(item["offset"] + item["length"], True)
        if right > left:
            entities.append(dict(item, offset=left, length=right-left))
    return {"caption": caption, "caption_entities": entities, "show_caption_above_media": False}
