"""Telegram DM chrome only. Never apply these transforms to post content."""
import html
import re

SMALL = str.maketrans("ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡˣʏᴢ", "abcdefghijklmnopqrstuvwxyz")
TAG = re.compile(r"(</?(?:a|b|strong|i|em|u|ins|s|strike|del|span|code|pre|tg-emoji|tg-spoiler|blockquote)\b[^>]*>)", re.I)
ENTITY = re.compile(r"(&(?:lt|gt|amp|quot|#\d+|#x[\da-f]+);)", re.I)
STYLED = re.compile(r"[ᴀ-ᶿɪʀʟʏʙꜱǫˣ\U0001d400-\U0001d7ff]")
SUCCESS = re.compile(
    r"^(?:success(?:ful(?:ly)?)?|done|completed|saved|published|updated|added|removed|deleted|replaced)\b"
    r"|^.{0,55}\b(?:successfully|saved|published|updated|completed|added|removed|deleted|copied|sent|promoted|replaced|finished)(?:[.!✔✨\s]|$)", re.I)
NEGATIVE = re.compile(r"\b(?:failed|failure|cannot|error|unable|not|couldn['’]t|nothing|never|no|please|will|should|can|must|if|missing|unsuccessful)\b|❌|⚠", re.I)


def button_label(label, small_caps):
    raw = str(label or "").strip()
    clean = re.sub(r"^(?:[✚➕+❮‹«←⬅🔙\ufe0f]\s*)+", "", raw)
    key = clean.translate(SMALL).lower()
    if re.match(r"^add\b", key):
        return "✚ " + small_caps(clean)
    if re.match(r"^(?:go )?back\b", key):
        return "❮❮ " + small_caps(clean)
    return small_caps(raw)


def is_back(button):
    return isinstance(button, dict) and bool(re.match(
        r"^(?:go )?back\b", re.sub(r"^[^a-z0-9]+", "", str(button.get("text", "")).translate(SMALL).lower())))


def _escaped(value):
    return "".join(part if i % 2 else html.escape(part, quote=False)
                   for i, part in enumerate(ENTITY.split(value)))


def _italic(value):
    """Keep existing markup and stylized words intact, including multiline code."""
    chunks = []
    depth = 0
    for i, token in enumerate(TAG.split(value)):
        if i % 2:
            depth += -1 if token.startswith("</") else 1
            chunks.append(token)
        elif depth or not token.strip():
            chunks.append(_escaped(token))
        else:
            # Merge adjacent plain words to avoid Telegram's entity limit.
            parts = []
            for word in re.findall(r"\S+\s*|\s+", token):
                styled = bool(STYLED.search(word))
                if parts and parts[-1][0] == styled:
                    parts[-1][1] += word
                else:
                    parts.append([styled, word])
            for styled, span in parts:
                span = _escaped(span)
                if styled or not span.strip() or span.strip() == "✨":
                    chunks.append(span)
                else:
                    chunks.append(re.sub(r"^(\s*)(.*?)(\s*)$", r"\1<i>\2</i>\3", span, flags=re.S))
    return "".join(chunks)


def panel(value, title=None):
    value = str(value or "").strip()
    first, _, rest = value.partition("\n")
    if title and not re.search(r"<(?:b|strong|u|ins)>", first, re.I) and (
            not rest or len(first) > 72 or first.startswith("<i>")):
        first, rest = title, value
    # Do not uppercase hrefs, HTML entities, usernames or case-sensitive values.
    first = re.sub(r"</?(?:b|strong|u|ins|i|em)>", "", first, flags=re.I).strip()
    heading = re.sub(r"(<a\b[^>]*>.*?</a>|<code>.*?</code>|<[^>]+>|&(?:\w+|#\d+);|@\w+|https?://\S+)|([^<@&]+)",
                     lambda m: m[1] or m[2].translate(SMALL).upper(), first, flags=re.I)
    heading = "".join(part if i % 2 else _escaped(part)
                      for i, part in enumerate(TAG.split(heading)))
    rest = re.sub(r"(?m)^\s*━{4,}\s*$", "", rest).strip()
    return f"<u><b>{heading}</b></u>" + ("\n\n" + _italic(rest) if rest else "")


def prompt(value, *, success=None, html_mode=True):
    value = str(value or "")
    plain = TAG.sub("", value).strip().split("\n", 1)[0].translate(SMALL)
    if success is None:
        success = (plain.startswith(("✅", "✔")) or SUCCESS.search(plain)) and not NEGATIVE.search(plain)
    if success and "✨" not in plain:
        value = "✨ " + re.sub(r"^\s*[✅✔]\ufe0f?\s*", "", value)
    return _italic(value if html_mode else html.escape(value, quote=False))


def with_back(rows, parent=None, direct=False):
    clean = []
    found = False
    for row in rows:
        items = []
        for item in row:
            if is_back(item):
                if direct or found:
                    continue
                found = True
                if parent and item.get("callback_data") == "root":
                    item = dict(item, callback_data=parent)
            items.append(item)
        if items:
            clean.append(items)
    if parent and not direct and not found:
        clean.append([{"text": "❮❮ ʙᴀᴄᴋ", "callback_data": parent}])
    return clean

def is_notice(value):
    plain = TAG.sub("", str(value)).strip().translate(SMALL).lower()
    return bool(re.match(r"^(?:❌|⚠|failed|invalid|could not|error|save failed|nothing to |no buttons|the (?:template|post) could not)", plain)
                or "could not be saved" in plain or "final save failed" in plain)


def is_cancel(button):
    label = button.get("text", "") if isinstance(button, dict) else str(button)
    return bool(re.match(r"^[^a-z]*cancel\b", label.translate(SMALL).lower()))
