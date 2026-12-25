"""Render saved Telegram text entities over literal source values."""
import re
import unicodedata

VARIABLES = {
    "name": "Anime title",
    "season": "Season number or label, including leading zeros",
    "episode": "Episode number and any extra text on that line",
    "audio": "Audio language and tags such as #Official",
    "quality": "All listed qualities, in the original order",
    "divider": "The original divider, including its length",
    "branding": "Channel username or link from the post",
}
KEYS = tuple(VARIABLES)
TOKEN = re.compile(r"\{ong_([a-zA-Z0-9_]+)\}")
_SMALL = str.maketrans("ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡʏᴢғ", "abcdefghijklmnopqrstuvwyzf")
_LABELS = {"season":"season", "episode":"episode", "audio":"audio", "audio track":"audio",
           "quality":"quality", "presented by":"branding", "powered by":"branding",
           "branding":"branding", "title":"name", "anime name":"name", "name":"name"}


_IPA = str.maketrans("ɑɓɔɗɛɸɡɦɪʝƙʟɱɴɵƥʠɹsʈʉʋʍχʏʐ", "abcdefghijklmnopqrstuvwxyz")
_BRAND = re.compile(r"(?:https?://|tg://|(?:www\.)?(?:t\.me|telegram\.me)/)[^\s<>]+|(?<!\w)@[a-zA-Z0-9_]{3,32}", re.I)
_LABELS.update({"ep":"episode", "episodes":"episode", "language":"audio", "resolution":"quality",
                "anime":"name", "series":"name", "season number":"season", "episode number":"episode"})


def _label(label):
    clean = unicodedata.normalize("NFKD", label).casefold().translate(_SMALL).translate(_IPA)
    clean = "".join(c for c in clean if unicodedata.category(c) not in ("Mn", "Me", "Cf"))
    return re.sub(r"[^a-z]+", " ", clean).strip()


def fields(text, entities=()):
    values = {}
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        if not any(c.isalnum() for c in raw) and (
                any(unicodedata.category(c) in ("Pd", "Pc") or "\u2500" <= c <= "\u257f" for c in raw)
                or re.search(r"([^\s])\1+", raw)):
            values.setdefault("divider", raw)
            continue
        line = raw.lstrip(" •‣➥◉▪➤▸➜►»●✓◆◇★✦❖")
        parts = re.split(r"[:：︰﹕]|\s+[-–—]\s+|(?<=[^\s])[-–—](?=\s|\d)", line, maxsplit=1)
        key = _LABELS.get(_label(parts[0]))
        brand = _BRAND.search(line)
        if brand:
            values["branding"] = brand[0].rstrip(".,)]}>")
        if key and len(parts) == 2:
            if key != "branding" and parts[1].strip():
                values[key] = parts[1].strip()
        elif not brand and "name" not in values and line:
            values["name"] = line
    for item in reversed(entities or []):
        if item.get("type") == "text_link" and item.get("url"):
            values.setdefault("branding", item["url"])
            break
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
    values = fields(source.get("caption") or source.get("text") or "",
                    source.get("caption_entities") or source.get("entities"))
    edits, pieces, cursor = [], [], 0
    for match in TOKEN.finditer(text):
        value = values.get(match[1], "")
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
