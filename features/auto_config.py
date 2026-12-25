"""Permanent /auto policy. Jobs own independent copies, never a live reference."""

import copy
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from features import anime, anime_autolinks as helpers, change

AUDIO = os.getenv("CAPTION_AUDIO", "")
BRANDING = os.getenv("CAPTION_BRANDING", "")
SCHEMA = DEFAULT_VERSION = 1
HISTORY_LIMIT = 10
MAX_BYTES = 98304
EXTRA_MEDIA = ("sticker", "photo", "video", "animation", "audio", "voice", "video_note", "document")
TEMPLATES = ("season_heading", "episode_heading", "video_caption", "poster_caption")
STICKERS = ("season_sticker", "episode_sticker")
PHOTOS = ("poster_photo", "video_cover")
LIMITS = {
    "scan_batch": (1, 64, 16),
    "scan_workers": (1, 4, 4),
    "media_workers": (1, 8, 8),
    "scan_progress": (1, 512, 64),
    "episode_progress": (1, 50, 5),
    "metadata_batch": (1, 100, 50),
    "prompt_timeout": (5, 120, helpers.PROMPT_TIMEOUT),
    "count_timeout": (10, 300, helpers.COUNT_TIMEOUT),
    "forward_delay_ms": (120, 3000, 120),
    "button_columns": (1, 4, 2),
}
ALIASES = ("episode_prefixes", "season_prefixes", "title_aliases")
DESTINATIONS = ("processing", "delivery", "links_channel")
QUALITY_DEFAULTS = (
    ("480", "SD", ["sd", "standard definition"]),
    ("720", "HD", ["hd", "high definition"]),
    ("1080", "FHD", ["fhd", "full hd"]),
)
DEFAULT_KEYS = tuple(row[0] for row in QUALITY_DEFAULTS)


def quality_row(key, label=None, field_aliases=()):
    name = "4K" if key == "2160" else key + "p"
    caption = name + (f" [{label}]" if label else "")
    return dict(
        key=key,
        name=name,
        caption=caption,
        button=caption,
        helper="",
        aliases=[key + "p"] + (["4k"] if key == "2160" else []),
        field_aliases=list(field_aliases),
    )


def defaults():
    return {
        **dict.fromkeys(TEMPLATES + PHOTOS),
        **{k: [] for k in STICKERS},
        **{k: v[2] for k, v in LIMITS.items()},
        **{k: [] for k in ALIASES},
        "qualities": [quality_row(*row) for row in QUALITY_DEFAULTS],
        "processing": list(reversed(list(dict.fromkeys(change._FIXED_DESTINATIONS)))),
        "delivery": list(dict.fromkeys(anime._FIXED_DESTINATIONS)),
        "links_channel": helpers.DEFAULT_LINKS_CHANNEL,
        "helpers": list(helpers.HELPER_BOTS),
        "season_heading_enabled": True,
        "episode_heading_enabled": True,
        "caption_above": False,
        "allow_video_documents": True,
        "require_season": False,
        "require_title": False,
        "audio": AUDIO,
        "branding": BRANDING,
    }


class SettingsError(ValueError):
    """A validation message safe to show in the owner's settings panel."""


def require(condition, message):
    if not condition:
        raise SettingsError(message)


def string(value, limit, empty=False):
    require(
        isinstance(value, str) and (empty or value.strip()) and len(value) <= limit and "\x00" not in value,
        f"Expected text of up to {limit} characters.",
    )


def unique_strings(items, maximum, size):
    require(type(items) is list and len(items) <= maximum, f"Use a list of up to {maximum} values.")
    for item in items:
        string(item, size)
        require(item == item.strip() and "\n" not in item, "Use one trimmed value per item.")
    require(len(set(x.casefold() for x in items)) == len(items), "Duplicate values are not allowed.")


def valid_file(file_id):
    require(
        isinstance(file_id, str) and re.fullmatch(r"[\w-]{1,512}", file_id, re.ASCII),
        "Invalid Telegram file reference.",
    )


def _url(value):
    string(value, 1000)
    url = urlsplit(value)
    require(
        url.scheme in {"https", "http"}
        and url.hostname
        and not url.username
        and not url.password
        and not re.search(r"[\s\\]", value),
        "Invalid link.",
    )


def u16(value):
    return len(value.encode("utf-16-le")) // 2


def placeholders(key):
    fields = ["title", "season", "episodes", "audio", "branding", "qualities"]
    if key != "season_heading":
        fields.extend(["episode", "0count"])
    if key == "video_caption":
        fields.extend(["quality", "qualityD", "fullquality", "fullqualityD", "resolution"])
    return fields


TOKEN = re.compile(r"\{([^{}]+)\}")


def validate_template(key, template):
    require(
        type(template) is dict and set(template) == {"text", "entities", "buttons"},
        "Invalid template fields.",
    )
    text, entities, rows = (template[k] for k in ("text", "entities", "buttons"))
    string(text, 1024 if key.endswith("caption") else 4096)
    require(not re.search("[{}]", TOKEN.sub("", text)), "Unmatched template braces.")
    tokens = set()
    for m in TOKEN.finditer(text):
        name = m[1].strip()
        count = change._count_pattern().fullmatch(m[0]) if key != "season_heading" else None
        quality = change._quality_pattern().fullmatch(m[0]) if key == "video_caption" else None
        require(
            name in placeholders(key) or count or quality, "Unknown placeholder. See the template panel."
        )
        if count:
            require(len(m[0]) <= 28 and 0 < int(count["multiplier"] or 1) <= 1000, "Invalid count.")
        tokens.add("episode" if count else "quality" if quality else name)
    required = {
        "episode_heading": {"episode"},
        "video_caption": {"quality", "episode"},
        "season_heading": {"season"},
        "poster_caption": {"episode"},
    }
    require(required[key] <= tokens, "Include " + ", ".join(sorted(required[key])) + " placeholders.")
    require(type(entities) is list and len(entities) <= 100, "Invalid Telegram entity list.")
    bounds = {0}
    pos = 0
    for ch in text:
        pos += u16(ch)
        bounds.add(pos)
    for entity in entities:
        require(type(entity) is dict, "Invalid entity.")
        kind = entity.get("type")
        extras = {"text_link": "url", "custom_emoji": "custom_emoji_id", "pre": "language"}
        allowed = {
            "bold",
            "italic",
            "underline",
            "strikethrough",
            "spoiler",
            "code",
            "pre",
            "blockquote",
            "expandable_blockquote",
            "text_link",
            "custom_emoji",
            "url",
            "mention",
            "hashtag",
            "cashtag",
            "bot_command",
            "email",
            "phone_number",
        }
        require(
            kind in allowed and set(entity) <= {"type", "offset", "length", extras.get(kind)},
            "Unsupported entity or attribute.",
        )
        start, length = entity.get("offset"), entity.get("length")
        require(
            type(start) is int
            and type(length) is int
            and length > 0
            and start in bounds
            and start + length in bounds,
            "Invalid UTF-16 entity offsets.",
        )
        if kind == "text_link":
            _url(entity.get("url"))
        if kind == "custom_emoji":
            require(re.fullmatch(r"\d{1,24}", entity.get("custom_emoji_id", "")), "Invalid emoji.")
        if kind == "pre":
            string(entity.get("language", ""), 64, True)
    require(type(rows) is list and len(rows) <= 8, "Invalid keyboard.")
    for row in rows:
        require(type(row) is list and 0 < len(row) <= 8, "Invalid button row.")
        for button in row:
            require(
                type(button) is dict and set(button) <= {"text", "url", "style", "icon_custom_emoji_id"},
                "Only URL buttons can be reused.",
            )
            string(button.get("text"), 64)
            _url(button.get("url"))
            require(
                button.get("style", "primary") in ("primary", "danger", "success"), "Invalid button style."
            )
            if "icon_custom_emoji_id" in button:
                require(re.fullmatch(r"\d{1,24}", button["icon_custom_emoji_id"]), "Invalid button icon.")


def validate(cfg, *, allow_empty_destination=False, saved=None):
    base = defaults()
    require(type(cfg) is dict and set(cfg) == set(base), "Unknown or missing configuration fields.")
    encoded = json.dumps(cfg, ensure_ascii=False, allow_nan=False)
    require(
        len(encoded.encode()) <= MAX_BYTES
        and not re.search(
            r"mongodb(?:\+srv)?://|\b\d{6,}:[A-Za-z0-9_-]{24,}|(?:api_hash|mt_session|bot_token|password)\s*[:=]",
            encoded,
            re.I,
        ),
        "Configuration is too large or contains credential-like text.",
    )
    for key, default in base.items():
        if type(default) is bool:
            require(type(cfg[key]) is bool, "Expected a toggle.")
    for key, (low, high, _) in LIMITS.items():
        require(type(cfg[key]) is int and low <= cfg[key] <= high, f"{key} must be {low}–{high}.")
    for key in ("audio", "branding"):
        string(cfg[key], 80, empty=allow_empty_destination)
        require(not re.search(r"[{}\r\n]", cfg[key]), "Use a single literal line.")
    for key in ALIASES:
        unique_strings(cfg[key], 30, 100 if key == "title_aliases" else 24)
        for item in cfg[key]:
            if key == "title_aliases":
                require(
                    item.count("=") == 1 and all(s.strip() for s in item.split("=")), "Use alias=title."
                )
            else:
                require(re.fullmatch(r"[\w -]+", item), "Use literal words, not regular expressions.")
    for key in PHOTOS:
        if cfg[key] is not None:
            valid_file(cfg[key])
    for key in STICKERS:
        items = cfg[key]
        require(type(items) is list and len(items) <= 5, "Use up to five items per list.")
        for item in items:
            validate_extra(item)
    for key in TEMPLATES:
        if cfg[key] is not None:
            validate_template(key, cfg[key])
    for key in DESTINATIONS:
        if allow_empty_destination and key == "links_channel" and cfg[key] == 0:
            continue
        ids = [cfg[key]] if key == "links_channel" else cfg[key]
        require(
            type(ids) is list
            and len(ids) <= (max(8, len(base[key])) if key != "links_channel" else 1)
            and (ids or allow_empty_destination)
            # PyMongo returns Telegram's long chat IDs as bson.int64.Int64.
            and all(isinstance(i, int) and not isinstance(i, bool) and -(2**52) < i < 0 for i in ids)
            and len(ids) == len(set(ids)),
            f"Choose distinct channel or group IDs for {key}.",
        )
    # Existing deployments can publish to a configured backup or output chat.
    # Preserve only those exact role pairs. Reject newly introduced collisions.
    def overlaps(routes):
        sources = set(routes["processing"])
        final = set(routes["delivery"])
        output = {routes["links_channel"]}
        return sources & final, sources & output, final & output

    require(
        all(current <= (original | prior) for current, original, prior in
            zip(overlaps(cfg), overlaps(base), overlaps(saved or base))),
        "Choose separate destinations for new routes.",
    )
    unique_strings(cfg["helpers"], 8, 32)
    require(
        (cfg["helpers"] or allow_empty_destination) and all(re.fullmatch(r"[a-z][a-z0-9_]{1,28}bot", s, re.I) for s in cfg["helpers"]),
        "Use supported File Bot usernames without @.",
    )
    qs = cfg["qualities"]
    require(type(qs) is list and 1 <= len(qs) <= 8, "Choose one to eight required qualities.")
    from features import auto

    aliases = set()
    for row in qs:
        require(type(row) is dict and set(row) == set(base["qualities"][0]), "Invalid quality fields.")
        require(re.fullmatch(r"[1-9][0-9]{2,3}", row["key"]), "Use a resolution in pixels.")
        require(row["helper"] == "" or row["helper"] in cfg["helpers"], "Unknown File Bot mapping.")
        for key in ("name", "caption", "button"):
            string(row[key], 48)
            require(not re.search(r"[{}\r\n]", row[key]), "Invalid quality text.")
        for key in ("aliases", "field_aliases"):
            unique_strings(row[key], 12, 32)
            for item in row[key]:
                norm = auto._normalise(item)
                require(
                    re.fullmatch(r"[\w -]+", norm) and norm not in aliases,
                    "Invalid or overlapping quality alias.",
                )
                aliases.add(norm)
                if re.fullmatch(r"\d+p", norm):
                    require(norm == row["key"] + "p", "Resolution alias does not match.")
        require(row["key"] + "p" in row["aliases"], "Keep the resolution alias, e.g. 720p.")
    for k in ("key", "name", "button"):
        unique_strings([row[k] for row in qs], 8, 48)
    for row in qs:
        for value in [row["name"], row["caption"], *row["aliases"], *row["field_aliases"]]:
            require(
                auto._quality("Quality: " + value, cfg) == row["key"], "Ambiguous or undetectable quality."
            )
    return cfg


def load(collection, *, snapshot=False, editor=False):
    if collection is None:
        raise RuntimeError("Settings storage is unavailable.")
    initial = {
        "schema": SCHEMA,
        "defaults_version": DEFAULT_VERSION,
        "revision": 0,
        "processing_order_swapped": True,
        "settings": defaults(),
        "history": [],
        "updated_by": None,
        "updated_at": datetime.now(timezone.utc),
    }
    key = {"_id": "auto"}
    # History can hold ten large template snapshots. Intake needs only the live revision.
    if snapshot and hasattr(collection, "full_name"):
        doc = collection.find_one(key, {"history": 0})
        if doc and doc.get("processing_order_swapped") and not any(
                isinstance(doc["settings"].get(k), dict) for k in STICKERS):
            doc["history"] = []
        else:
            doc = collection.find_one(key)
    else:
        doc = collection.find_one(key)
    if doc is None:
        collection.update_one(key, {"$setOnInsert": initial}, upsert=True)
        doc = collection.find_one(key)
    require(
        doc and doc.get("schema") == SCHEMA and doc.get("defaults_version") == DEFAULT_VERSION,
        "Unsupported stored settings version.",
    )
    legacy = any(isinstance(doc["settings"].get(k), dict) for k in STICKERS)
    for entry in [doc, *doc["history"]]:
        clear_legacy_stickers(entry["settings"])
    if not doc["revision"]:
        # A new installation may still be completing shared setup. A saved
        # revision and every queued snapshot keep their independent values.
        initial_values = defaults()
        for k in (*DESTINATIONS, "helpers", "audio", "branding"):
            if not doc["settings"].get(k):
                doc["settings"][k] = initial_values[k]
    # Role overlaps saved by the original installation remain valid even after
    # its global defaults have been removed. Draft edits still use the prior route.
    try:
        validate(doc["settings"], allow_empty_destination=doc["revision"] == 0, saved=doc["settings"])
    except SettingsError as exc:
        # Show repairable values only in the editor. Never run a job or migrate
        # a broken revision until a corrected draft passes normal validation.
        if (not editor or not isinstance(doc["settings"], dict)
                or set(doc["settings"]) != set(defaults()) or "credential" in str(exc)):
            raise
        return dict(doc, validation_error=str(exc))
    if not doc.get("processing_order_swapped"):
        # Migrate the live policy once; never alter settings snapshots in jobs.
        prior = copy.deepcopy(doc["settings"])
        if len(prior["processing"]) == 2:
            doc["settings"]["processing"] = list(reversed(prior["processing"]))
        previous = {k: doc[k] for k in ("revision", "updated_at", "updated_by")}
        previous["settings"] = prior
        changes = {"settings": doc["settings"], "processing_order_swapped": True,
                   "revision": doc["revision"] + (1 if prior["delivery"] else 0),
                   "history": ([previous] + doc["history"])[:HISTORY_LIMIT],
                   "updated_at": datetime.now(timezone.utc)}
        updated = collection.update_one(dict(key, revision=doc["revision"]), {"$set": changes})
        require(updated.matched_count == 1, "Settings changed. Open /auto_settings again.")
        doc.update(changes)
        legacy = False
    if legacy:
        updated = collection.update_one(dict(key, revision=doc["revision"]),
                                        {"$set": {"settings": doc["settings"], "history": doc["history"]}})
        require(updated.matched_count == 1, "Settings changed. Open /auto_settings again.")
    return doc


def save(collection, uid, revision, settings):
    doc = load(collection, editor=True)
    require(doc["revision"] == revision, "Settings changed. Open /auto_settings again.")
    validate(settings, saved=doc["settings"])
    previous = {k: doc[k] for k in ("revision", "settings", "updated_at", "updated_by")}
    changes = dict(
        settings=copy.deepcopy(settings),
        revision=revision + 1,
        updated_by=uid,
        processing_order_swapped=True,
        updated_at=datetime.now(timezone.utc),
        history=([previous] + doc["history"])[:HISTORY_LIMIT],
    )
    result = collection.update_one(
        {"_id": "auto", "revision": revision, "schema": SCHEMA}, {"$set": changes}
    )
    require(result.matched_count == 1, "Settings changed. Open /auto_settings again.")
    return revision + 1


def export_data(doc):
    validate(doc["settings"], saved=doc["settings"])
    return json.dumps(
        {k: doc[k] for k in ("schema", "defaults_version", "settings")},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()


def import_data(data, *, saved=None):
    require(len(data) <= MAX_BYTES + 512, "File too large.")

    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "Duplicate JSON field.")
        return result

    obj = json.loads(data, object_pairs_hook=unique)
    require(
        type(obj) is dict
        and set(obj) == {"schema", "defaults_version", "settings"}
        and type(obj["schema"]) is int
        and obj["schema"] == SCHEMA
        and type(obj["defaults_version"]) is int
        and obj["defaults_version"] == DEFAULT_VERSION,
        "Unsupported backup version or fields.",
    )
    clear_legacy_stickers(obj["settings"])
    return validate(obj["settings"], saved=saved)


def keys(cfg):
    return tuple(row["key"] for row in cfg["qualities"]) if cfg else DEFAULT_KEYS


def episode_token(job):
    # Older queued jobs may still carry an unpadded starting episode.
    start = job.get("first_episode_display") or job.get("first_episode", "01")
    return "{" + str(start).zfill(2) + "count}"


def render(template, cfg, job, quality=None):
    """Expand literals without interpreting markup. Remap original Telegram UTF-16 spans."""
    parsed = job.get("parsed_details", {})
    token = episode_token(job)
    fields = dict(
        title=parsed.get("title", ""),
        season=parsed.get("season_display") or parsed.get("season", ""),
        episodes=parsed.get("episodes") or "",
        episode=token,
        audio=cfg["audio"],
        branding=cfg["branding"],
        qualities=" | ".join(q["name"] for q in cfg["qualities"]),
    )
    if quality:
        fields["resolution"] = quality["key"] + "p"
    text = template["text"]
    changes = []

    def sub(m):
        name = m[1].strip()
        if quality and change._quality_pattern().fullmatch(m[0]):
            label = quality["caption" if name.lower().endswith("d") else "name"]
            value = ("𝐐ᴜᴀʟɪᴛʏ: " if name.lower().startswith("full") else "") + label
        elif name == "0count":
            value = token
        else:
            value = str(fields.get(name, m[0]))
        changes.append((u16(text[: m.start()]), u16(text[: m.end()]), u16(value)))
        return value

    output = TOKEN.sub(sub, text)

    def offset(n, end=False):
        delta = 0
        for a, b, width in changes:
            if n <= a:
                break
            if n < b:
                return a + delta + (width if end else 0)
            delta += width - (b - a)
        return n + delta

    entities = []
    for e in template["entities"]:
        start = offset(e["offset"])
        length = offset(e["offset"] + e["length"], True) - start
        if length:
            entities.append(dict(e, offset=start, length=length))
    return output, entities


def button_rows(cfg, original, links):
    require(original and original.get("inline_keyboard"), "Missing shared /caption buttons.")
    buttons = [b for row in original["inline_keyboard"] for b in row]
    rows = []
    for q in cfg["qualities"]:
        source = next((b for b in buttons if q["key"] in b["text"]), buttons[0])
        require(q["key"] in links, "Missing a required File Bot link.")
        if not rows or len(rows[-1]) == cfg["button_columns"]:
            rows.append([])
        rows[-1].append(dict(source, text=q["button"], url=links[q["key"]]))
    return rows


def clear_legacy_stickers(settings):
    # Version 1 stored one pack/file object per slot. Keep other settings intact.
    if isinstance(settings, dict):
        for key in STICKERS:
            if isinstance(settings.get(key), dict):
                settings[key] = []


def validate_extra(item):
    require(type(item) is dict and set(item) == {"kind", "file_id", "text", "entities"}, "Invalid item.")
    kind, content = item["kind"], item["text"]
    require(kind in (*EXTRA_MEDIA, "text"), "Unsupported item type.")
    require(isinstance(content, str) and u16(content) <= (4096 if kind == "text" else 1024), "Invalid item length.")
    if kind == "text":
        require(item["file_id"] == "" and content.strip(), "Send non-empty text.")
    else:
        valid_file(item["file_id"])
    if kind in ("sticker", "video_note"):
        require(not content, "This media cannot have a caption.")
    require(type(item["entities"]) is list and len(item["entities"]) <= 100, "Invalid formatting.")
    for entity in item["entities"]:
        require(isinstance(entity, dict) and type(entity.get("offset")) is int
                and type(entity.get("length")) is int and entity["length"] > 0
                and 0 <= entity["offset"] <= u16(content) - entity["length"]
                and isinstance(entity.get("type"), str), "Invalid formatting.")


def extra_request(chat_id, item):
    validate_extra(item)
    kind = item["kind"]
    payload = {"chat_id": chat_id}
    if kind != "text":
        payload[kind] = item["file_id"]
    if item["text"]:
        payload["text" if kind == "text" else "caption"] = item["text"]
    if item["entities"]:
        payload["entities" if kind == "text" else "caption_entities"] = item["entities"]
    method = "sendMessage" if kind == "text" else "send" + kind.title().replace("_", "")
    return method, payload


def check_resources(tg, cfg, previous=None, *, saved=None):
    """Read-only checks. No sample data is ever sent to helpers or destinations."""
    import asyncio

    previous = previous or {}
    validate(cfg, saved=saved or previous)
    if any(cfg[k] != previous.get(k) for k in DESTINATIONS):
        bot_id = None
        for dest in cfg["processing"] + cfg["delivery"]:
            valid, error, _, bot_id = anime._validate_target(tg, dest, bot_id)
            require(valid, error)
        asyncio.run(helpers.check_peers(cfg, destinations_only=True))
    if any(cfg[k] != previous.get(k) for k in STICKERS + PHOTOS):
        media = [item["file_id"] for k in STICKERS for item in cfg[k] if item["kind"] != "text"]
        for file_id in media + [cfg[k] for k in PHOTOS]:
            if file_id:
                require(tg("getFile", {"file_id": file_id}).get("ok"), "Inaccessible media reference.")
