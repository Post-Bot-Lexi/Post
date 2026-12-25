"""Telegram DM chrome only. Never apply these transforms to post content."""
import html
import re

SMALL = str.maketrans("ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡˣʏᴢ", "abcdefghijklmnopqrstuvwxyz")
TAG = re.compile(r"(</?(?:a|b|strong|i|em|u|ins|s|strike|del|span|code|pre|tg-emoji|tg-spoiler|blockquote)\b[^>]*>)", re.I)
ENTITY = re.compile(r"(&(?:lt|gt|amp|quot|#\d+|#x[\da-f]+);)", re.I)
SUCCESS = re.compile(
    r"^(?:success(?:ful(?:ly)?)?|done|completed|saved|published|updated|added|removed|deleted|replaced)\b"
    r"|^.{0,55}\b(?:successfully|saved|published|updated|completed|added|removed|deleted|copied|sent|promoted|replaced|finished|verified|configured|applied|restored|granted|enabled|disabled|cleared|cancelled)(?:[.!✔✨\s]|$)", re.I)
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
    literal = 0
    for i, token in enumerate(TAG.split(value)):
        if i % 2:
            if re.match(r"</?(?:i|em|code|pre|tg-emoji)\b", token, re.I):
                literal += -1 if token.startswith("</") else 1
            chunks.append(token)
        else:
            span = _escaped(token)
            if not literal and span.strip() and span.strip() != "✨":
                span = re.sub(r"^(\s*)(.*?)(\s*)$", r"\1<i>\2</i>\3", span, flags=re.S)
            chunks.append(span)
    return "".join(chunks)


def _guidance(heading, rows):
    """Use the available actions to explain short, data-dependent pages."""
    buttons = [b for row in rows for b in row if isinstance(b, dict)]
    labels = [str(b.get("text", "")).translate(SMALL).strip(" ✚❮").lower() for b in buttons
              if not is_back(b) and not is_cancel(b)]
    if any(b.get("copy_text") for b in buttons):
        return "Tap a copy button to save its value to your clipboard."
    if "start" in labels:
        return "Review the saved tasks before tapping Start to process the queue."
    if any("remove" in name for name in labels):
        return "Select the item you want to remove from this list."
    if "confirm" in labels:
        return "Review the details above before confirming this action."
    if "preview" in labels:
        return "Open the preview to check the formatting before saving."
    if any("retry" in name for name in labels):
        return "Check the details above and retry the failed operation."
    if any(name.startswith("add") for name in labels):
        return "Use the Add button to include another item in this list."
    if any(is_back(b) for b in buttons):
        return "Tap Back to return to the previous page without making further changes."
    name = html.unescape(TAG.sub("", heading)).strip().lower()
    return f"Select one of the options below to continue with {name or 'this task'}."


def panel(value, title=None, *, rows=None):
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
    if rows and len(html.unescape(TAG.sub("", rest)).strip()) < 48:
        hint = _escaped(_guidance(heading, rows))
        rest = (rest + "\n\n" + hint).strip()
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
