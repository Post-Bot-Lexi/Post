"""Automatic Anime publishing pipeline joining /change, File Bots and /anime.

All job records are temporary and are deleted after success or cancellation.
The module deliberately reuses the live /caption, /change and /anime engines.
"""
import asyncio
import copy
import os
import tempfile
import re
import secrets
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from html.parser import HTMLParser

try:
    from pymongo import MongoClient
except Exception:
    MongoClient = None

from core import delivery_pin
from core import telegram_limits
from features import anime, change, auto_config as policy

_EXPECTED_QUALITIES = policy.DEFAULT_KEYS
_SETTINGS = None
_DRAFT_BOOT = secrets.token_hex(12)
_DRAFT_STEPS = {"first", "last", "details"}
_FIRST_PROMPT = "AUTO · STEP 1/3\nForward the FIRST video in the range (any labelled quality), or send its Telegram link."


def configure_storage(db):
    global _SETTINGS, _DB_CLIENT
    _SETTINGS = db["settings"]
    _DB_CLIENT = db.client


def _settings(job):
    return job.get("auto_settings") or policy.defaults()


def _keys(job):
    return policy.keys(job.get("auto_settings"))


_SMALL_CAPS = str.maketrans({
    "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ғ": "f",
    "ɢ": "g", "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l",
    "ᴍ": "m", "ɴ": "n", "ᴏ": "o", "ᴘ": "p", "ǫ": "q", "ʀ": "r",
    "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v", "ᴡ": "w", "ˣ": "x",
    "ʏ": "y", "ᴢ": "z",
})
_LOCK = threading.RLock()
_STATES = {}
_RUNNING = set()
_CANCEL_REQUESTED = set()
_DB_CLIENT = None
_JOBS = None
_ITEMS = None
_CAPTION_PARSE = None
_CAPTION_BUILD = None
_CAPTION_ESCAPE = None
_CAPTION_BUTTONS = None
_CAPTION_SEASON_BUILDER = None
_CAPTION_EPISODE_BUILDER = None


class _AutoCancelled(BaseException):
    pass


class _AutoUncertainDelivery(Exception):
    pass


def set_caption_engine(
    parse_input, build_formats, html_escape, fake_buttons=None,
    season_builder=None, episode_builder=None,
):
    """Inject the exact /caption builders and button layout from bot.py."""
    global _CAPTION_PARSE, _CAPTION_BUILD, _CAPTION_ESCAPE, _CAPTION_BUTTONS
    global _CAPTION_SEASON_BUILDER, _CAPTION_EPISODE_BUILDER
    _CAPTION_PARSE = parse_input if callable(parse_input) else None
    _CAPTION_BUILD = build_formats if callable(build_formats) else None
    _CAPTION_ESCAPE = html_escape if callable(html_escape) else None
    _CAPTION_BUTTONS = copy.deepcopy(fake_buttons) if isinstance(fake_buttons, dict) else None
    _CAPTION_SEASON_BUILDER = season_builder if callable(season_builder) else None
    _CAPTION_EPISODE_BUILDER = episode_builder if callable(episode_builder) else None


def _collections():
    global _DB_CLIENT, _JOBS, _ITEMS
    if _JOBS is not None and _ITEMS is not None:
        return _JOBS, _ITEMS
    uri = os.environ.get("MONGODB_URI", "").strip()
    database = os.environ.get("MONGODB_DATABASE", "").strip()
    if not uri or not database or MongoClient is None:
        return None, None
    try:
        _DB_CLIENT = _DB_CLIENT if _DB_CLIENT is not None else MongoClient(
            uri,
            serverSelectionTimeoutMS=4000,
            connectTimeoutMS=4000,
            appname="PostAutoTemporaryJobs",
        )
        db = _DB_CLIENT[database]
        _JOBS = db["auto_jobs_temp"]
        _ITEMS = db["auto_job_items_temp"]
        _JOBS.create_index([("uid", 1), ("status", 1)], name="auto_temp_uid_status")
        _ITEMS.create_index([("job_id", 1), ("kind", 1)], name="auto_temp_job_kind")
        _ITEMS.create_index(
            [("job_id", 1), ("episode", 1), ("quality_order", 1)],
            name="auto_temp_source_order",
        )
        return _JOBS, _ITEMS
    except Exception as exc:
        print(f"AUTO TEMP DB INIT ERROR: {type(exc).__name__}: {exc}", flush=True)
        _DB_CLIENT = _JOBS = _ITEMS = None
        return None, None


def _save_job(job, **changes):
    jobs, _ = _collections()
    if jobs is None:
        return False
    job.update(changes)
    job["updated_at"] = datetime.now(timezone.utc)
    try:
        payload = dict(job)
        payload.pop("_id", None)
        # A stale worker must never resurrect a cancelled or deleted job.
        if not payload.get("cancel_requested"):
            payload.pop("cancel_requested", None)
        key = {"_id": str(job["job_id"]), "uid": int(job["uid"])}
        if job.get("step") == "first" and not job.get("_id"):
            jobs.insert_one({**payload, **key})
            job["_id"] = key["_id"]
            return True
        result = jobs.update_one({**key, "status": "active"}, {"$set": payload})
        return result.matched_count == 1
    except Exception as exc:
        print(f"AUTO JOB SAVE ERROR job={job.get('job_id')}: {exc}", flush=True)
        return False


def _active_jobs(uid):
    jobs, _ = _collections()
    if jobs is None:
        raise RuntimeError("Temporary job storage is unavailable.")
    return sorted(jobs.find({"uid": int(uid), "status": "active"}),
                  key=lambda j: (int(j.get("queue_index") or 0), str(j.get("_id"))))


def _current_job(uid):
    saved = _active_jobs(uid)
    # Jobs waiting for phase two must never hide the interrupted task on restart.
    interrupted = next((j for j in saved if j["step"] not in {"queued", "filebots_ready"}), None)
    ready = next((j for j in saved if j["step"] == "filebots_ready"), None)
    return interrupted or ready or (saved[-1] if saved else None)


def _queue_count(uid):
    jobs, _ = _collections()
    if hasattr(jobs, "count_documents"):
        return jobs.count_documents({"uid": int(uid), "status": "active"})
    return len(_active_jobs(uid))


def _queue_controls(tg, job):
    label = str(job.get("anime_name") or "Season")[:100]
    count = _queue_count(job["uid"])
    return _panel(tg, job, f"AUTO · TASK {job.get('queue_index', count)}\n"
                  f"✨ {label} saved. {count} queued.\n"
                  "Forward the next FIRST video or tap Start. All tasks finish /change before link generation and delivery.",
                  [[{"text": "Start", "callback_data": "auto:start"}]])


def _begin_queue(tg, uid):
    saved = _active_jobs(uid)
    if not saved or any(j["step"] != "queued" for j in saved):
        return False
    return _advance_queue(tg, saved[0], start=True)


def _advance_queue(tg, job, start=False):
    uid = int(job["uid"])
    jobs, _ = _collections()
    with _LOCK:
        if uid in _CANCEL_REQUESTED or (start and uid in _RUNNING):
            return False
        claim = jobs.update_one({"_id": job["_id"], "uid": uid, "status": "active",
                                 "step": "queued", "cancel_requested": {"$ne": True}},
                                {"$set": {"step": "scanning"}})
        if not claim.matched_count:
            return False
        job["step"] = "scanning"
        _STATES[uid] = job["job_id"]
        if start:
            return _start_worker(tg, job)
        return True


def _load_job(uid):
    jobs, _ = _collections()
    if jobs is None:
        return None
    job_id = _STATES.get(int(uid))
    try:
        if job_id:
            job = jobs.find_one({"_id": str(job_id), "uid": int(uid), "status": "active"})
            if job:
                return job
        job = _current_job(uid)
        if job:
            _STATES[int(uid)] = str(job.get("job_id") or job.get("_id"))
            return job
    except Exception as exc:
        raise RuntimeError("Temporary job state could not be read.") from exc
    return None


def _put_item(job_id, key, payload):
    _, items = _collections()
    if items is None:
        return False
    try:
        record = dict(payload)
        record["job_id"] = str(job_id)
        record["updated_at"] = datetime.now(timezone.utc)
        items.update_one(
            {"_id": str(key)},
            {"$set": record},
            upsert=True,
        )
        return True
    except Exception as exc:
        print(f"AUTO TEMP ITEM SAVE ERROR job={job_id} key={key}: {exc}", flush=True)
        return False


def _get_item(job_id, key):
    _, items = _collections()
    if items is None:
        raise RuntimeError("Temporary storage unavailable.")
    return items.find_one({"_id": str(key), "job_id": str(job_id)})


def _iter_items(job_id, query=None, sort=None, projection=None):
    _, items = _collections()
    if items is None:
        raise RuntimeError("Temporary storage unavailable.")
    cursor = items.find({**(query or {}), "job_id": str(job_id)}, projection)
    yield from (cursor.sort(sort) if sort else cursor)


def _claim(job, key, kind):
    """Reserve the unique Mongo key before any non-idempotent Telegram call."""
    _, items = _collections()
    if items is None:
        raise RuntimeError("Temporary storage unavailable.")
    job_id = str(job["job_id"])
    try:
        items.insert_one({"_id": str(key), "kind": "pending", "job_id": job_id,
                          "operation": kind, "updated_at": datetime.now(timezone.utc)})
        return True
    except Exception as exc:
        saved = _get_item(job_id, key)
        if kind in {"processed", "delivery"} and saved and saved.get("kind") == "retry_authorized" and saved.get("operation") == kind:
            if items.update_one({"_id": key, "job_id": job_id, "kind": "retry_authorized"},
                                {"$set": {"kind": "pending"}}).matched_count:
                return True
        if saved and saved.get("kind") == "waiting" and saved.get("operation") == kind:
            # A server rejection is the only unfinished mutation safe to replay.
            with telegram_limits.operation(lambda: _check_cancel(job["uid"])):
                telegram_limits.gate.wait("bot", until=saved.get("retry_at"))
            _wait_checkpoint(job, key)(None)
            return True
        if saved and saved.get("kind") == kind:
            if kind == "processed" and saved.get("destination_message_id"):
                return False
            if kind == "delivery" and saved.get("sent") and saved.get("message_id"):
                return False
        raise _AutoUncertainDelivery("Delivery unverified. Check Telegram before restarting.") from exc


def _wait_checkpoint(job, key):
    def transition(deadline):
        _, items = _collections()
        entering = deadline is not None
        result = items.update_one(
            {"job_id": str(job["job_id"]), "_id": key, "kind": "pending" if entering else "waiting"},
            {"$set": {"kind": "waiting" if entering else "pending", "retry_at": deadline}})
        if not result.matched_count:
            raise _AutoUncertainDelivery("Cannot verify ownership of the pending Telegram operation.")
    return transition


def _find_items(job_id, query=None, sort=None):
    return list(_iter_items(job_id, query, sort) or [])


def _cleanup_job(uid, job_id):
    jobs, items = _collections()
    if jobs is None or items is None:
        return False
    key = {"_id": str(job_id), "uid": int(uid)}
    try:
        if not jobs.update_one(key, {"$set": {"status": "cleanup_pending"}}).matched_count:
            return False
        items.delete_many({"job_id": str(job_id)})
        if items.find_one({"job_id": str(job_id)}) or not jobs.delete_one(key).deleted_count:
            return False
    except Exception as exc:
        print(f"AUTO TEMP CLEANUP PENDING job={job_id}: {exc}", flush=True)
        return False
    with _LOCK:
        if _STATES.get(int(uid)) == str(job_id):
            _STATES.pop(int(uid), None)
        if int(uid) not in _RUNNING:
            _CANCEL_REQUESTED.discard(int(uid))
    return True


def _check_cancel(uid):
    if int(uid) in _CANCEL_REQUESTED:
        raise _AutoCancelled()


def _plain_font(value):
    return unicodedata.normalize("NFKC", str(value or "")).translate(_SMALL_CAPS)


def _normalise(value):
    return re.sub(r"\s+", " ", _plain_font(value)).strip().casefold()


def _message_text(message):
    return str((message or {}).get("text") or (message or {}).get("caption") or "")


def _episode_number(value, cfg=None):
    text = _normalise(value)
    matches = {int(m.group(1)) for m in re.finditer(
        r"\b(?:(?:episode|ep)\s*(?:number|no\.?)?\s*[:#._ '’‘-]*|s\d{1,3}\s*e\s*)0*(\d{1,4})\b", text)}
    if cfg:
        for prefix in cfg["episode_prefixes"]:
            matches.update(int(m[1]) for m in re.finditer(
                r"(?<![a-z0-9])" + re.escape(_normalise(prefix)) + r"[\s:._#=-]*(\d{1,4})\b", text))
    if matches:
        return next(iter(matches)) if len(matches) == 1 else None
    return anime._bulk_detect_episode(text)


def _episode_display(value, episode):
    text = _normalise(value)
    patterns = (
        r"\b(?:episode|ep)\s*(?:number|no\.?)?\s*[:#._ '’‘-]*(0*\d{1,4})\b",
        r"\bs\d{1,3}\s*e\s*(0*\d{1,4})\b",
    )
    for pattern in patterns:
        matches = list(re.finditer(pattern, text, re.I))
        values = {match.group(1) for match in matches}
        if len(values) == 1:
            return next(iter(values)).zfill(2)
    return str(int(episode)).zfill(2)


def _quality_text(value):
    # Fold decimal scripts and formatting marks only in the detection copy.
    raw = "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch
                  for ch in _plain_font(value)
                  if unicodedata.category(ch) not in {"Cf", "Mn", "Me"})
    # Cyrillic er, Greek rho and decorative P forms only after a resolution.
    return re.sub(r"(?<!\d)(\d{3,4})[ \t]*[pPрРρΡϱᑭ🅿🅟🄿ᵖᴘ](?![a-zA-Z0-9])",
                  r"\1p", raw)



def _quality(value, cfg=None):
    raw = _quality_text(value)
    fields = re.findall(r"(?im)^[^\w\n]*quality[ \t]*[:=\-][ \t]*([^\r\n]*)", raw)
    if len(fields) > 1:
        return None
    candidates = _normalise(fields[0] if fields else raw)
    candidates = re.sub(r"\bfull\s*hd\b", "fhd", candidates)
    candidates = re.sub(r"\bultra\s*hd\b", "uhd", candidates)
    patterns = [
        (r"(?<![a-z0-9])(?:2160p|4k)(?![a-z0-9])", "4k"),
        (r"(?<![a-z0-9])1080p(?![a-z0-9])", "1080"),
        (r"(?<![a-z0-9])720p(?![a-z0-9])", "720"),
        (r"(?<![a-z0-9])480p(?![a-z0-9])", "480"),
    ]
    if fields:
        patterns.extend([
            (r"(?<![a-z0-9])(?:uhd|ultra\s*hd)(?![a-z0-9])", "4k"),
            (r"(?<![a-z0-9])(?:fhd|full\s*hd)(?![a-z0-9])", "1080"),
            (r"(?<![a-z0-9])(?:hd|high\s*definition)(?![a-z0-9])", "720"),
            (r"(?<![a-z0-9])(?:sd|standard\s*definition)(?![a-z0-9])", "480"),
        ])
    if cfg and len(cfg["qualities"]) == len(policy.QUALITY_DEFAULTS) and all(
            q["key"] == key and q["aliases"] == [key + "p"] and q["field_aliases"] == extra
            for q, (key, _, extra) in zip(cfg["qualities"], policy.QUALITY_DEFAULTS)):
        cfg = None
    if cfg:
        # Keep reserved numeric resolutions, including unsupported ones, as
        # conflicting evidence. Only configured field aliases are otherwise active.
        patterns = patterns[:4]
        for row in cfg["qualities"]:
            words = row["aliases"] + (row["field_aliases"] if fields else [])
            for word in words:
                literal = re.escape(_normalise(word)).replace(r"\ ", r"\s*")
                patterns.append((r"(?<![a-z0-9])" + literal + r"(?![a-z0-9])", row["key"]))
    found = set()
    for pattern, quality in patterns:
        if re.search(pattern, candidates, re.I):
            found.add("2160" if cfg and quality == "4k" else quality)
    return next(iter(found)) if len(found) == 1 else None


def _season_number(value, cfg=None):
    text = _normalise(value)
    patterns = (
        r"\bseason\s*(?:(?:number|no\.?)\s*)?[:#=\-]?\s*(\d{1,3})\b",
        r"\bs(\d{1,3})\s*e\s*\d{1,4}\b",
    )
    if cfg:
        patterns += tuple(r"(?<![a-z0-9])" + re.escape(_normalise(prefix)) + r"[\s:._#=-]*(\d{1,3})\b"
                          for prefix in cfg["season_prefixes"])
    # NFKC converts the trailing season in "Episode'- 2 S¹" to S1.
    patterns += (r"\b(?:episode|ep)[:#._ '’‘-]*\d{1,4}\s+s(\d{1,3})\b",)
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if match:
            return int(match.group(1))
    return None


def _source_text(message):
    raw = _message_text(message)
    if not raw.strip():
        raw = str(((message.get("document") or {}).get("file_name")) or "")
    return raw


def _unlabelled(analysed):
    if analysed["episode"] is not None or analysed["quality"] is not None:
        return False
    # Conflicting or malformed labels must not be mistaken for absent metadata.
    raw = _normalise(_quality_text(_source_text(analysed["message"])))
    return not re.search(r"\b(?:episode|ep|quality|s\d+e\d+|\d{3,4}p|4k)\b", raw)


def _analyse_message(message, source_id, cfg=None):
    raw = _source_text(message)
    episode = _episode_number(raw, cfg)
    quality = _quality(raw, cfg)
    season = _season_number(raw, cfg)
    minimal = {
        "message_id": int(source_id),
        "_change_source_message_id": int(source_id),
        "text": message.get("text"),
        "entities": copy.deepcopy(message.get("entities") or []),
        "caption": message.get("caption"),
        "caption_entities": copy.deepcopy(message.get("caption_entities") or []),
        "video": copy.deepcopy(message.get("video") or {}),
        "document": copy.deepcopy(message.get("document") or {}),
        "reply_markup": copy.deepcopy(message.get("reply_markup") or {}),
    }
    keys = policy.keys(cfg)
    return {
        "source_id": int(source_id),
        "episode": episode,
        "quality": quality,
        "quality_order": (keys.index(quality) if quality in keys else 99),
        "season": season,
        "message": minimal,
    }


def _season_display(job):
    parsed = job.get("parsed_details") or {}
    return str(parsed.get("season_display") or parsed.get("season") or "")


def _source_key(job_id, source_id):
    return "{}:source:{}".format(job_id, int(source_id))


def _processed_key(job_id, source_id, destination):
    return "{}:processed:{}:{}".format(job_id, int(source_id), int(destination))


def _delivery_key(job_id, destination, part):
    return "{}:delivery:{}:{}".format(job_id, int(destination), str(part))


def _missing_qualities(job):
    start = int(job.get("first_episode") or 0)
    end = int(job.get("last_episode") or 0)
    by_episode = {}
    for item in _iter_items(job["job_id"], {"kind": "source"}, projection={"episode": 1, "quality": 1}):
        episode = int(item.get("episode") or 0)
        by_episode.setdefault(episode, {}).setdefault(str(item.get("quality")), 0)
        by_episode[episode][str(item.get("quality"))] += 1
    missing = []
    duplicates = []
    for episode in range(start, end + 1):
        counts = by_episode.get(episode, {})
        absent = [quality for quality in _keys(job) if not counts.get(quality)]
        repeated = [quality for quality in _keys(job) if counts.get(quality, 0) > 1]
        if repeated:
            duplicates.append((episode, repeated))
        if absent:
            missing.append((episode, absent))
    return missing, duplicates


def _store_source(job, analysed):
    if analysed.get("episode") is None or analysed.get("quality") not in _keys(job):
        return False
    return _put_item(
        job["job_id"],
        _source_key(job["job_id"], analysed["source_id"]),
        {
            "kind": "source",
            "source_id": int(analysed["source_id"]),
            "episode": int(analysed["episode"]),
            "quality": str(analysed["quality"]),
            "quality_order": int(analysed["quality_order"]),
            "season": analysed.get("season"),
            "message": analysed["message"],
        },
    )


def _validate_source_metadata(job, analysed):
    episode = analysed.get("episode")
    quality = analysed.get("quality")
    if episode is None:
        return "Episode number missing or ambiguous."
    if quality is None:
        return "Quality missing or ambiguous."
    if quality not in _keys(job):
        if _keys(job) != policy.DEFAULT_KEYS:
            return "Required source qualities: " + ", ".join(_keys(job))
        return "Only 480p, 720p and 1080p source videos are accepted."
    start = int(job.get("first_episode") or episode)
    end = int(job.get("last_episode") or episode)
    if episode < start or episode > end:
        return "Episode {} is outside the selected range {}–{}.".format(episode, start, end)
    count = int((job.get("parsed_details") or {}).get("episodes") or 0)
    if count and (end - start + 1 > count or (start == 1 and episode > count)):
        return "Episode range exceeds the Season Details count."
    video = analysed["message"].get("video") or {}
    # Quality comes from the caption or the configured sequence, independent of video dimensions.
    cfg = job.get("auto_settings")
    if cfg:
        if not cfg["allow_video_documents"] and not video:
            return "This configuration requires native video."
    expected_season = int((job.get("parsed_details") or {}).get("season") or 0)
    actual_season = analysed.get("season")
    if actual_season is not None and expected_season and int(actual_season) != expected_season:
        return "Season mismatch: source says {}, Season Details says {}.".format(actual_season, expected_season)
    if not change._change_message_is_video(analysed["message"]):
        return "The supplied source is not a video."
    return ""


class _HTMLToTelegramEntities(HTMLParser):
    _TAGS = {
        "b": "bold", "strong": "bold",
        "i": "italic", "em": "italic",
        "u": "underline", "ins": "underline",
        "s": "strikethrough", "strike": "strikethrough", "del": "strikethrough",
        "code": "code", "pre": "pre", "tg-spoiler": "spoiler",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.stack = []
        self.entities = []

    def _text(self):
        return "".join(self.parts)

    def _offset(self):
        return len(self._text().encode("utf-16-le")) // 2

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs or [])
        if tag == "br":
            self.parts.append("\n")
            return
        entity_type = self._TAGS.get(tag)
        extra = {}
        if tag == "blockquote":
            entity_type = "expandable_blockquote" if "expandable" in attrs else "blockquote"
        elif tag == "a" and attrs.get("href"):
            entity_type = "text_link"
            extra["url"] = attrs["href"]
        elif tag == "tg-emoji" and attrs.get("emoji-id"):
            entity_type = "custom_emoji"
            extra["custom_emoji_id"] = attrs["emoji-id"]
        if entity_type:
            self.stack.append((tag, entity_type, self._offset(), extra))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        index = next((i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i][0] == tag), None)
        if index is None:
            return
        _, entity_type, start, extra = self.stack.pop(index)
        end = self._offset()
        if end > start:
            entity = {"type": entity_type, "offset": start, "length": end - start}
            entity.update(extra)
            self.entities.append(entity)

    def finish(self):
        end = self._offset()
        while self.stack:
            _, entity_type, start, extra = self.stack.pop()
            if end > start:
                entity = {"type": entity_type, "offset": start, "length": end - start}
                entity.update(extra)
                self.entities.append(entity)
        self.entities.sort(key=lambda item: (int(item["offset"]), -int(item["length"])))
        return self._text(), self.entities


def _html_to_entities(value):
    parser = _HTMLToTelegramEntities()
    parser.feed(str(value or ""))
    parser.close()
    return parser.finish()


def _shared_html(parsed, cfg):
    # Capture the canonical builders once per accepted job, including the keyboard.
    formats = _CAPTION_BUILD(dict(parsed, _caption_audio=cfg["audio"], _caption_branding=cfg["branding"]))
    if len(formats) < 3:
        raise RuntimeError("/caption did not produce all three Anime formats.")
    return {"video_caption": formats[1], "poster_caption": formats[2],
            "episode_heading": _CAPTION_EPISODE_BUILDER("{0count}"),
            "season_heading": _CAPTION_SEASON_BUILDER(parsed),
            "buttons": _caption_fake_buttons()}


def _caption_artifacts(job, quality=None):
    if not (
        _CAPTION_PARSE and _CAPTION_BUILD and _CAPTION_ESCAPE
        and _CAPTION_SEASON_BUILDER and _CAPTION_EPISODE_BUILDER
    ):
        raise RuntimeError("/caption format engine was not registered by bot.py.")
    parsed = job.get("parsed_details") or {}
    cfg = _settings(job)
    shared = job.get("shared_html") or _shared_html(parsed, cfg)
    token = policy.episode_token(job)
    def build(key):
        template = cfg[key]
        if template is not None:
            return policy.render(template, cfg, job, quality)
        value = str(shared[key]).replace("{0count}", token)
        if key == "poster_caption":
            value = value.replace("480p | 720p | 1080p", _CAPTION_ESCAPE(" | ".join(
                row["name"] for row in cfg["qualities"])))
        if key == "video_caption" and quality:
            value = value.replace("{qualityD}", _CAPTION_ESCAPE(quality["caption"]))
        return _html_to_entities(value)
    change_text, change_entities = build("video_caption")
    anime_text, anime_entities = build("poster_caption")
    episode_text, episode_entities = build("episode_heading")
    season_text, season_entities = build("season_heading")
    if len(change_text) > 1024:
        raise RuntimeError("The generated /change caption exceeds Telegram's 1024-character video caption limit.")
    if len(anime_text) > 1024:
        raise RuntimeError("Generated episode photo caption exceeds 1,024 characters.")
    if max(len(episode_text), len(season_text)) > 4096:
        raise RuntimeError("A generated /anime text format exceeds Telegram's 4096-character message limit.")
    return {
        "change_caption": change_text,
        "change_entities": change_entities,
        "anime_text": anime_text,
        "anime_entities": anime_entities,
        "episode_text": episode_text,
        "episode_entities": episode_entities,
        "season_text": season_text,
        "season_entities": season_entities,
    }


def _admin_ok(msg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    return (
        bool(uid)
        and str(chat.get("type") or "") == "private"
        and uid in admin_ids
        and bool(is_admin(uid))
    )


def _panel(tg, job, text, rows=None):
    uid = int(job["uid"])
    if not rows and not text.startswith("AUTO · "):
        return tg("sendMessage", {"chat_id": uid, "text": str(text)[:3900]})
    rows = [[button for button in row if button.get("callback_data") != "auto:cancel"]
            for row in copy.deepcopy(rows or [])]
    rows = [row for row in rows if row]
    if job.get("step") in _LINK_ERRORS and not rows and text.startswith("AUTO · PAUSED"):
        rows = _link_options()
    if (job.get("step") in {"delivery_uncertain", "change_uncertain", "configuration_failed"}
            and not text.startswith(("AUTO · CONFIRM", "AUTO · TASK"))
            and not any(b.get("callback_data", "").startswith("auto:clear:") for row in rows for b in row)):
        if job["step"] == "delivery_uncertain" and next(_iter_items(job["job_id"], {"kind": "pending", "operation": "delivery"}), None):
            rows.append([_action("Check & Retry Post", "redeliver")])
        rows.append([_action("Skip This Task", "omit")])
    if job.get("step") in _UNSAFE_REPLAY and not rows and job.get("status") == "active" and not text.startswith("AUTO · TASK"):
        rows.append([_action("Remove All Saved Tasks", "remove")])
    for row in rows:
        for button in row:
            button["callback_data"] += ":" + job["job_id"]
    markup = {"inline_keyboard": rows}
    panel_id = int(job.get("panel_message_id") or 0)
    payload = {
        "chat_id": uid,
        "text": str(text)[:3900],
        "reply_markup": markup,
        "_bypass_active_panel_router": True,
    }
    if panel_id:
        return tg("editMessageText", dict(payload, message_id=panel_id))
    if not rows:
        payload.pop("reply_markup", None)
    result = tg("sendMessage", payload)
    if result.get("ok"):
        new_id = int((result.get("result") or {}).get("message_id") or 0)
        if new_id:
            job["panel_message_id"] = new_id
            _save_job(job)
    return result


def _finish_panel(tg, job, notice):
    label = str(job.get("anime_name") or "Auto")[:120]
    return _panel(tg, job, f"AUTO · TASK {job.get('queue_index', 1)}\n{label}\n{notice}")


def _delete_input(tg, uid, message_id):
    if message_id:
        try:
            tg("deleteMessage", {"chat_id": int(uid), "message_id": int(message_id)})
        except Exception:
            pass


def _photo_cover(tg, uid, msg, cover_id):
    if msg.get("photo"):
        return cover_id
    from core import media_reuse
    token = os.environ.get("BOT_TOKEN", "").strip()
    with media_reuse.conversion(token, "photo", cover_id) as (cached, confirm):
        if cached:
            return cached
        converted = _convert_cover(tg, uid, cover_id, token)
        confirm(converted)
        return converted


def _convert_cover(tg, uid, cover_id, token):
    # Telegram cannot reuse a Document file_id as a Photo.
    from PIL import Image, ImageOps
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cover")
        change._download_cover(token, cover_id, path)
        with Image.open(path) as image:
            if image.width * image.height > 25000000:
                raise ValueError("Cover image is too large. Send a Telegram photo.")
            photo = ImageOps.exif_transpose(image).convert("RGB")
            photo.thumbnail((4096, 4096))
            photo.save(path + ".jpg", "JPEG", quality=95)
        with open(path + ".jpg", "rb") as file:
            response = change._telegram_http_post(
                change.API.format(token) + "/sendPhoto",
                data={"chat_id": uid, "disable_notification": "true"},
                files={"photo": file}, timeout=(5, 45)).json()
    sent = response.get("result") or {}
    try:
        photo_id = change._cover_id({"photo": sent.get("photo")})
        if not photo_id:
            raise RuntimeError("Telegram did not return a reusable photo.")
        return photo_id
    finally:
        _delete_input(tg, uid, sent.get("message_id"))


def _validate_configuration(tg, cfg=None):
    cfg = cfg or policy.defaults()
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN is missing. Cannot send video covers.")
    change_destinations = list(cfg["processing"])
    anime_destinations = list(cfg["delivery"])
    if not change_destinations:
        raise RuntimeError("The existing /change processing destinations are not configured.")
    if not anime_destinations:
        raise RuntimeError("ANIME_DESTINATION_ID is missing; the existing /anime final destination is not configured.")
    for destination in change_destinations:
        allowed, reason = change._bot_admin_check(tg, destination, require_post=True)
        if not allowed:
            raise RuntimeError("Existing /change destination {} permission check failed: {}".format(destination, reason))
    bot_id = None
    for destination in anime_destinations:
        valid, error, _chat_data, bot_id = anime._validate_target(tg, destination, bot_id)
        if not valid:
            raise RuntimeError("Existing /anime destination {} permission check failed: {}".format(destination, error))
    from features import anime_autolinks
    anime_autolinks._read_settings()
    asyncio.run(anime_autolinks.check_peers(cfg))
    return {
        "change_destinations": change_destinations,
        "anime_destinations": anime_destinations,
    }


def _inspect_one(tg, uid, source_chat, source_id):
    with telegram_limits.operation(lambda: _check_cancel(uid)):
        message, error = change._inspect_change_source_message(
            tg, int(source_chat), int(source_id), int(uid)
        )
    return int(source_id), message, error


def _scan_range(tg, job):
    start_id, end_id = int(job["first_id"]), int(job["last_id"])
    if end_id < start_id or end_id - start_id + 1 > 10000:
        raise RuntimeError("The selected source range is invalid or exceeds 10,000 message IDs.")
    _, items = _collections()
    if items is None:
        raise RuntimeError("Temporary MongoDB storage is unavailable.")
    # A completed batch is durable. Re-read only an uncheckpointed suffix.
    resume = int(job.get("scan_done") or 0) if "scan_sources" in job else 0
    if not 0 <= resume <= end_id - start_id + 1:
        raise RuntimeError("Invalid scan checkpoint.")
    if not resume:
        items.delete_many({"job_id": str(job["job_id"]), "kind": "source"})
    elif resume < end_id - start_id + 1:
        items.delete_many({"job_id": str(job["job_id"]), "kind": "source",
                           "source_id": {"$gte": start_id + resume}})
    job["step"] = "scanning"
    job["scan_total"] = end_id - start_id + 1
    job["scan_done"] = resume
    if not _save_job(job):
        raise RuntimeError("Could not save the temporary scan checkpoint.")
    _panel(tg, job, "AUTO · SCANNING\nChecking every source message in ascending order…")
    cfg = _settings(job)
    batch_size = cfg["scan_batch"]
    with ThreadPoolExecutor(max_workers=min(cfg["scan_workers"], batch_size)) as executor:
        return _scan_batches(tg, job, executor, cfg, start_id, end_id)


def _show_bad_sources(tg, job, ids):
    """Leave exact problem posts in the owner's DM, independent of scan probes."""
    failed = []
    for mid in dict.fromkeys(ids):
        _check_cancel(job["uid"])
        try:
            result = tg("forwardMessage", {"chat_id": int(job["uid"]),
                        "from_chat_id": int(job["source_chat_id"]), "message_id": int(mid),
                        "disable_notification": True})
            if result.get("ok"):
                continue
        except Exception:
            pass
        failed.append(str(mid))
    if failed:
        return "\nCould not forward source IDs: " + ", ".join(failed[:30])
    return ""



def _scan_batches(tg, job, executor, cfg, start_id, end_id):
    uid = int(job["uid"])
    issues = list(job.get("scan_issues", []))
    bad_ids = list(job.get("bad_source_ids", []))
    repairable = job.get("repairable_scan", not issues)
    ignored = int(job.get("scan_ignored", 0))
    source_count = int(job.get("scan_sources", 0))
    # Older checkpoints contain only explicitly identified sources.
    mode = job.get("scan_mode") or ("labels" if source_count else "")
    keys = _keys(job)
    gap = job.get("scan_gap")
    batch_size = cfg["scan_batch"]

    def inspect(source_id):
        with telegram_limits.operation(lambda: _check_cancel(uid)):
            return _inspect_one(tg, uid, job["source_chat_id"], source_id)

    for batch_start in range(start_id + job["scan_done"], end_id + 1, batch_size):
        _check_cancel(uid)
        batch = list(range(batch_start, min(end_id + 1, batch_start + batch_size)))
        results = executor.map(inspect, batch)
        for source_id, message, error in results:
            _check_cancel(uid)
            if error is not None:
                if change._telegram_source_message_missing(error):
                    gap = gap or source_id
                    ignored += 1
                    continue
                bad_ids.append(source_id)
                repairable = False
                if change._telegram_source_message_unforwardable(error):
                    issues.append("Message {} cannot be inspected because Telegram blocks forwarding.".format(source_id))
                    continue
                issues.append("Message {} scan error: {}".format(
                    source_id, str(error.get("description") or "Unknown Telegram error")[:140]
                ))
                continue
            if not isinstance(message, dict) or not change._change_message_is_video(message):
                ignored += 1
                continue
            analysed = _analyse_message(message, source_id, job.get("auto_settings"))
            detected = "sequence" if _unlabelled(analysed) else "labels"
            mode = mode or detected
            if mode != detected:
                bad_ids.append(source_id)
                repairable = False
                issues.append(f"Message {source_id}: mixed labelled and unlabelled videos. "
                              "Sequence mode requires the entire range to be unlabelled.")
                continue
            if mode == "sequence":
                # Provisional until every batch has passed the same mode and count checks.
                episode_index, slot = divmod(source_count, len(keys))
                analysed.update(episode=episode_index + 1, quality=keys[slot], quality_order=slot)
            validation_error = _validate_source_metadata(job, analysed)
            if validation_error:
                bad_ids.append(source_id)
                if (source_id in (start_id, end_id) or not analysed["episode"]
                        or analysed["quality"] in keys or detected != "labels"):
                    repairable = False
                issues.append("Message {}: {}".format(source_id, validation_error))
                continue
            if not _store_source(job, analysed):
                raise RuntimeError("MongoDB could not save scanned source message {}.".format(source_id))
            source_count += 1
        job["scan_done"] = min(end_id - start_id + 1, batch_start + len(batch) - start_id)
        issues = issues[:12]
        job.update(scan_issues=issues, scan_sources=source_count, scan_ignored=ignored,
                   scan_mode=mode, scan_gap=gap, bad_source_ids=bad_ids, repairable_scan=repairable)
        jobs, _ = _collections()
        progress = {k: job[k] for k in ("scan_done", "scan_issues", "scan_sources", "scan_ignored", "scan_mode", "scan_gap")}
        progress.update(bad_source_ids=bad_ids, repairable_scan=repairable)
        progress["updated_at"] = datetime.now(timezone.utc)
        if not jobs.update_one({"_id": job["_id"], "uid": uid, "status": "active", "step": "scanning",
                                "cancel_requested": {"$ne": True}}, {"$set": progress}).matched_count:
            _check_cancel(uid)
            raise RuntimeError("MongoDB could not save scan progress.")
        if job["scan_done"] % cfg["scan_progress"] < batch_size or job["scan_done"] == job["scan_total"]:
            _panel(tg, job, "AUTO · SCANNING\nScanned {}/{} source IDs.\nVideos found: {}\nNon-video/deleted messages ignored: {}".format(
                job["scan_done"], job["scan_total"],
                source_count, ignored,
            ))
    if mode == "sequence" and not issues:
        if gap:
            issues.append(f"Message {gap} is missing. Cannot infer the sequence across a deleted message.")
        if source_count % len(keys):
            order = " → ".join(row["name"] for row in cfg["qualities"])
            issues.append(f"Incomplete sequence: {source_count} videos. Each episode needs {order}.")
    detail = _show_bad_sources(tg, job, bad_ids)
    if issues and not (bad_ids and repairable and mode == "labels"):
        job["step"] = "scan_failed"
        job["last_error"] = "\n".join(issues[:12]) + detail
        _save_job(job)
        _panel(
            tg, job,
            "AUTO · SCAN BLOCKED\n\n" + job["last_error"] +
            "\n\nCorrect the source and retry the full scan, or skip only this task.",
            [_scan_actions()],
        )
        return False
    first_item = _get_item(job["job_id"], _source_key(job["job_id"], start_id))
    last_item = _get_item(job["job_id"], _source_key(job["job_id"], end_id))
    if not first_item or not last_item:
        job["last_error"] = "The exact First or Last message was not a readable episode video."
        job["last_error"] += _show_bad_sources(tg, job, [mid for mid, item in
            ((start_id, first_item), (end_id, last_item)) if not item])
        job["step"] = "scan_failed"
        _save_job(job)
        _panel(tg, job, "AUTO · SCAN BLOCKED\n\n" + job["last_error"],
               [_scan_actions()])
        return False
    # Message IDs bound the scan only. Captions determine the episode span and slots.
    episodes = {int(row["episode"]) for row in
                _iter_items(job["job_id"], {"kind": "source"}, projection={"episode": 1})}
    first_episode, last_episode = min(episodes), max(episodes)
    total = int((job.get("parsed_details") or {}).get("episodes") or 0)
    if total and last_episode - first_episode + 1 > total:
        raise RuntimeError("The selected range exceeds the episode count in the Season Details.")
    if last_episode - first_episode + 1 > 10000:
        raise RuntimeError("The detected episode count is too large.")
    job["first_episode"] = first_episode
    job["last_episode"] = last_episode
    job["first_episode_display"] = str(first_episode).zfill(2)
    job["last_episode_display"] = str(last_episode).zfill(2)
    job["scan_ignored"] = ignored
    missing, duplicates = _missing_qualities(job)
    if duplicates:
        job["step"] = "scan_failed"
        def describe(entries):
            return "; ".join("Episode {:02d} {}".format(ep, "/".join(
                q["name"] for q in cfg["qualities"] if q["key"] in qualities))
                for ep, qualities in entries[:20])
        job["last_error"] = "Duplicate source qualities: " + describe(duplicates)
        if missing:
            job["last_error"] += "\nMissing qualities: " + describe(missing)
        repeated = {(ep, q) for ep, qualities in duplicates for q in qualities}
        job["last_error"] += _show_bad_sources(tg, job, [i["source_id"] for i in
            _iter_items(job["job_id"], {"kind": "source"}) if (i["episode"], i["quality"]) in repeated])
        _save_job(job)
        _panel(tg, job, "AUTO · SCAN BLOCKED\n\n" + job["last_error"] +
               "\nDuplicate versions are not guessed or silently discarded.",
               [_scan_actions()])
        return False
    if issues:
        job["last_error"] = "\n".join(issues[:12]) + detail
        if not missing:
            job["step"] = "scan_failed"
            _save_job(job)
            _panel(tg, job, "AUTO · SCAN BLOCKED\n" + job["last_error"], [_scan_actions()])
            return False
    if missing:
        job["step"] = "missing"
        job["missing_count"] = sum(len(qualities) for _, qualities in missing)
        _save_job(job)
        preview = "\n".join(
            "Episode {}: {}".format(episode, ", ".join(qualities))
            for episode, qualities in missing[:35]
        )
        if len(missing) > 35:
            preview += "\n…and {} more episodes.".format(len(missing) - 35)
        _panel(
            tg, job,
            "AUTO · MISSING QUALITY\n\n" + preview + "\n" + job.get("last_error", "") +
            "\n\nAdd the missing source messages. Processing will begin automatically when all " +
            ("480p, 720p and 1080p" if _keys(job) == policy.DEFAULT_KEYS else
             ", ".join(q["name"] for q in cfg["qualities"])) + " versions are present.",
            [
                [{"text": "ADD MISSING QUALITY", "callback_data": "auto:missing:add"}],
                _scan_actions(),
            ],
        )
        return False
    job["step"] = "change"
    _save_job(job)
    return True


def _scan_extra_message(tg, job, message):
    uid = int(job["uid"])
    if change._change_message_is_video(message) and message.get("message_id"):
        # DM IDs and source-channel IDs can overlap. Keep separate checkpoint keys.
        source_id = -int(message["message_id"])
        inspected, error = message, None
    else:
        source_chat, source_id = change._forwarded_source_message(message, tg)
        if not source_chat or not source_id:
            return "Send the missing video, forward it or paste its source link."
        if int(source_chat) != int(job["source_chat_id"]):
            return "For another channel, forward the video directly."
        inspected, error = change._inspect_change_source_message(tg, source_chat, source_id, uid)
    if error:
        return "Could not inspect that message: " + str(error.get("description") or "Telegram error")
    if not inspected or not change._change_message_is_video(inspected):
        return "The supplied message is not a readable video."
    analysed = _analyse_message(inspected, abs(source_id), job.get("auto_settings"))
    analysed["source_id"] = source_id
    if not _source_text(inspected).strip():
        missing, _ = _missing_qualities(job)
        slots = [(ep, q) for ep, qualities in missing for q in qualities]
        if len(slots) != 1:
            return "Include the episode and quality in the caption, e.g. Episode 02 720p."
        ep, quality = slots[0]
        analysed.update(episode=ep, quality=quality, quality_order=_keys(job).index(quality))
    validation_error = _validate_source_metadata(job, analysed)
    if validation_error:
        return validation_error
    existing = _get_item(job["job_id"], _source_key(job["job_id"], source_id))
    if existing:
        return "That source message is already included."
    present = {
        str(item.get("quality"))
        for item in _find_items(job["job_id"], {"kind": "source", "episode": int(analysed["episode"])})
    }
    if analysed["quality"] in present:
        return "Episode {} already has a {} source. Duplicate quality rejected.".format(
            analysed["episode"], analysed["quality"]
        )
    if not _store_source(job, analysed):
        return "Temporary MongoDB storage failed; the missing quality was not saved."
    return ""


def _mark_processed(job, destination, source_id, destination_mid, quality):
    source_item = _get_item(job["job_id"], _source_key(job["job_id"], source_id))
    if not source_item:
        return False
    key = _processed_key(job["job_id"], source_id, destination)
    return _put_item(
        job["job_id"],
        key,
        {
            "kind": "processed",
            "source_id": int(source_id),
            "destination_id": int(destination),
            "destination_message_id": int(destination_mid),
            "quality": str(quality),
            "episode": int(source_item["episode"]),
            "quality_order": _keys(job).index(str(quality)),
        },
    )


def _run_change(tg, job):
    uid = int(job["uid"])
    _check_cancel(uid)
    configuration = job.get("configuration") or {}
    destinations = list(configuration.get("change_destinations") or [])
    if not destinations:
        raise RuntimeError("The existing /change destinations are missing from the temporary job.")
    cfg = _settings(job)
    captions = {q["key"]: _caption_artifacts(job, q) for q in cfg["qualities"]}
    start, end = int(job["first_episode"]), int(job["last_episode"])
    total = end - start + 1
    # An explicit start or multiplier can look correct in a one-episode preview.
    # Validate the actual boundaries before reserving or publishing any video.
    for quality, artifacts in captions.items():
        for ordinal, episode in ((1, start), (total, end)):
            if cfg["video_caption"]:
                text, _ = change._replace_count(artifacts["change_caption"], artifacts["change_entities"], ordinal)
                policy.require(len(text) <= 1024 and _episode_number(text, cfg) == episode
                               and _quality(text, cfg) == quality,
                               "Video template does not identify the selected episode and quality.")
            for key in ("poster_caption", "episode_heading"):
                if cfg[key]:
                    field = "anime" if key == "poster_caption" else "episode"
                    text, _ = anime._replace_count_entities(artifacts[field + "_text"],
                                                             artifacts[field + "_entities"], ordinal)
                    policy.require(len(text) <= (1024 if field == "anime" else 4096),
                                   "Rendered template exceeds Telegram's message limit.")
    job["step"] = "change"
    if not _save_job(job):
        raise RuntimeError("Could not checkpoint the /change stage.")
    _panel(tg, job, "AUTO · CHANGE\nPreparing verified videos for Episode {}–{}…".format(start, end))
    for position, episode in enumerate(range(start, end + 1), 1):
        _check_cancel(uid)
        source_items = _find_items(
            job["job_id"],
            {"kind": "source", "episode": int(episode)},
            [("quality_order", 1)],
        )
        by_quality = {str(item.get("quality")): item for item in source_items}
        if any(quality not in by_quality for quality in _keys(job)) or len(source_items) != len(_keys(job)):
            raise RuntimeError("Episode {} does not have exactly one source for each required quality.".format(episode))
        for quality in _keys(job):
            _check_cancel(uid)
            source_item = by_quality[quality]
            source_id = int(source_item["source_id"])
            missing_destinations = [
                int(destination) for destination in destinations
                if _claim(job, _processed_key(job["job_id"], source_id, destination), "processed")
            ]
            if not missing_destinations:
                continue
            stage = {"480": 0, "720": 1, "1080": 2, "2160": 3}.get(quality, 0)
            artifacts = captions[quality]
            state = {
                "caption": artifacts["change_caption"],
                "entities": copy.deepcopy(artifacts["change_entities"]),
                "cover_id": str(cfg["video_cover"] or job["cover_id"]),
                "media_workers": cfg["media_workers"],
                "quality_label": next(row["name"] for row in cfg["qualities"] if row["key"] == quality),
                "auto_caption_above": cfg["caption_above"],
                "checkpoint_for": lambda dest: _wait_checkpoint(
                    job, _processed_key(job["job_id"], source_id, dest)),
                "quality_start": int(stage),
                "quality_final": int(stage),
                "quality_shift": 0,
                "count": int(position - 1),
                "progress_message_id": int(job.get("panel_message_id") or 0),
                "bot_messages": [int(job.get("panel_message_id") or 0)] if job.get("panel_message_id") else [],
            }

            checkpoint_failed = {"value": False}
            def delivered(destination, original_id, output_id, delivered_stage):
                if not _mark_processed(job, destination, -original_id if source_id < 0 else original_id, output_id, quality):
                    checkpoint_failed["value"] = True
                    raise RuntimeError("MongoDB could not checkpoint a delivered /change output.")

            report = change._copy_multiple_quality_rounds(
                tg,
                uid,
                state,
                uid if source_id < 0 else int(job["source_chat_id"]),
                abs(source_id),
                abs(source_id),
                missing_destinations,
                os.environ.get("BOT_TOKEN", "").strip(),
                source_messages=[dict(source_item["message"], **(
                    {"reply_markup": {"inline_keyboard": cfg["video_caption"]["buttons"]}}
                    if (cfg["video_caption"] or {}).get("buttons") else {}))],
                delivery_callback=delivered,
            )
            if checkpoint_failed["value"]:
                job["step"] = "change_uncertain"
                job["last_error"] = (
                    "A processed video may already exist in the /change destination, "
                    "but its temporary Message ID checkpoint failed. Automatic replay is blocked."
                )
                _save_job(job)
                _panel(
                    tg, job,
                    "AUTO · CHANGE DELIVERY CHECK REQUIRED\n\n" + job["last_error"] +
                    "\nCheck the latest destination messages before cancelling this job.",
                    [[{"text": "CANCEL TEMPORARY JOB", "callback_data": "auto:cancel"}]],
                )
                return False
            remaining = [
                destination for destination in missing_destinations
                if not (_get_item(job["job_id"], _processed_key(job["job_id"], source_id, destination)) or {}).get("destination_message_id")
            ]
            if remaining:
                raise _AutoUncertainDelivery(
                    "Episode {} {} processing did not complete for destination(s) {}.\n{}".format(
                        episode, quality, ", ".join(map(str, remaining)), str(report)[:1200]
                    )
                )
        job["change_progress"] = position
        if not _save_job(job):
            raise RuntimeError("Could not save /change progress after Episode {}.".format(episode))
        if position % cfg["episode_progress"] == 0 or position == total:
            _panel(
                tg, job,
                f"AUTO · CHANGE\nCompleted {position}/{total} episodes.\nCurrent: Episode {episode}.\n" +
                ("All three qualities use the supplied cover and current /caption Format 2."
                 if _keys(job) == policy.DEFAULT_KEYS and not cfg["video_cover"] and not cfg["video_caption"]
                 else f"All {len(captions)} qualities use the selected cover and video caption."),
            )
    # Verify every processing chat's saved receipts before marking this task ready.
    for dest in destinations:
        _processed_ids_for_filebots(job, dest)
    job["step"] = "filebots_ready"
    job["change_progress"] = total
    if not _save_job(job):
        raise RuntimeError("Could not checkpoint the completed /change stage.")
    return True


def _processed_ids_for_filebots(job, source_destination):
    records = _find_items(
        job["job_id"],
        {"kind": "processed", "destination_id": int(source_destination)},
        [("episode", 1), ("quality_order", 1)],
    )
    expected = (int(job["last_episode"]) - int(job["first_episode"]) + 1) * len(_keys(job))
    if len(records) != expected:
        raise RuntimeError(
            "The existing /change processing destination has {} verified outputs; expected {}.".format(
                len(records), expected
            )
        )
    keys = _keys(job)
    sources = {int(r["source_id"]): (int(r["episode"]), r["quality"]) for r in
               _iter_items(job["job_id"], {"kind": "source"},
                           projection={"source_id": 1, "episode": 1, "quality": 1})}
    ids = []
    for index, row in enumerate(records):
        offset, slot = divmod(index, len(keys))
        pair = (int(job["first_episode"]) + offset, keys[slot])
        source_id = int(row["source_id"])
        if (sources.get(source_id) != pair or (row["episode"], row["quality"]) != pair
                or row["quality_order"] != slot
                or row["_id"] != _processed_key(job["job_id"], source_id, source_destination)):
            raise RuntimeError("Saved /change receipt does not match the task, episode and quality.")
        ids.append(int(row["destination_message_id"]))
    if len(set(ids)) != expected or any(mid <= 0 for mid in ids):
        raise RuntimeError("Duplicate or invalid /change destination message IDs.")
    return ids


def _map_filebot_payloads(job, expected_total):
    from features.anime_autolinks import helper_link
    cfg = _settings(job)
    job_id = job["job_id"]
    destination = int(job["configuration"]["change_destinations"][0])
    expected = {int(item["destination_message_id"]): (int(item["episode"]), str(item["quality"]))
                for item in _iter_items(job_id, {"kind": "processed", "destination_id": destination})}
    pairs = {(n, q) for n in range(int(job["first_episode"]), int(job["last_episode"]) + 1)
             for q in _keys(job)}
    if len(expected) != expected_total or set(expected.values()) != pairs or len(pairs) != expected_total:
        raise RuntimeError("Processed video IDs are incomplete or duplicated.")
    links = {}
    for record in _iter_items(job_id, {"kind": "filebot"}):
        data = record["payload"]
        episode, quality = int(data["episode"]), str(data["quality"])
        url = data["url"]
        if (not helper_link(url, cfg["helpers"]) or url in links or
                expected.pop(int(data["source_id"]), None) != (episode, quality)):
            raise RuntimeError("File Bot link does not match a unique processed source.")
        links[url] = (episode, quality, int(data["message_id"]))
    if expected:
        raise RuntimeError("Missing verified File Bot links.")
    for url, (episode, quality, mid) in links.items():
        if not _put_item(job_id, f"{job_id}:link:{episode}:{quality}", {
            "kind": "link", "episode": episode, "quality": quality, "url": url,
            "quality_order": _keys(job).index(quality), "filebot_message_id": mid,
        }):
            raise RuntimeError("Could not save verified links.")
    return True


def _claim_filebots(job, destination, count):
    # Only the worker that owns the transition may talk to the helper bots.
    jobs, _ = _collections()
    if jobs is None:
        raise RuntimeError("File Bot checkpoint storage is unavailable.")
    changes = {"step": "filebots_started", "filebot_source_chat": destination,
               "filebot_expected": count, "updated_at": datetime.now(timezone.utc)}
    result = jobs.update_one(
        {"_id": str(job["job_id"]), "uid": int(job["uid"]), "status": "active",
         "step": "filebots_ready", "cancel_requested": {"$ne": True}},
        {"$set": changes},
    )
    if result.matched_count != 1:
        return False
    job.update(changes)
    return True


def _pause_connection(tg, job, resume):
    if _save_job(job, step="mt_reconnect", mt_resume=resume,
                 last_error="Restore the MTProto session, then reconnect to continue."):
        _panel(tg, job, "AUTO · CONNECTION PAUSED\n" + job["last_error"],
               [[_action("Reconnect & Continue", "reconnect")], [_action("Skip This Task", "omit")]])
    return False


def _run_filebots(tg, job):
    uid = int(job["uid"])
    from features.anime_autolinks import run_ids
    source_destination = int((job.get("configuration") or {}).get("change_destinations", [0])[0])
    message_ids = _processed_ids_for_filebots(job, source_destination)
    expected = len(message_ids)
    if not _claim_filebots(job, source_destination, expected):
        return False
    helpers = _settings(job)["helpers"]
    group = f"{len(helpers)} configured helper bots"
    _panel(tg, job, "AUTO · FILE BOTS\n" + (
        f"Checking existing links for {expected} videos without forwarding files…" if job.get("recheck")
        else f"Sending {expected} exact processed message IDs to {group}…"))

    def status(message):
        _check_cancel(uid)
        _panel(tg, job, "AUTO · FILE BOTS\n" + str(message)[:2600])

    def persist_payload(payload):
        _check_cancel(uid)
        message_id = int((payload or {}).get("message_id") or 0)
        if not message_id:
            raise RuntimeError("File Bot returned a generated post without a message ID.")
        key = "{}:filebot:{}".format(job["job_id"], message_id)
        if not _put_item(
            job["job_id"], key,
            {"kind": "filebot", "message_id": message_id, "payload": copy.deepcopy(payload)},
        ):
            raise RuntimeError("Could not temporarily save a generated File Bot link.")

    def save_progress(progress):
        _check_cancel(uid)
        if not _save_job(job, mt_progress=progress):
            raise RuntimeError("Cannot save helper progress.")
    status.progress_state = job.get("mt_progress")
    status.save_progress = save_progress

    def checkpoint(allocation, before, last):
        _check_cancel(uid)
        window = {"allocation": allocation, "bounds": [before + 1, last] if last and last > before else None}
        if not _save_job(job, link_window=window):
            raise RuntimeError("Cannot store the File Bot assignment.")
        print(f"AUTO LINK WINDOW job={job['job_id']} first={before + 1} last={last} count={expected}", flush=True)

    try:
        options = dict(_settings(job))
        if job.get("recheck"):
            if not (job.get("link_window") or {}).get("bounds"):
                raise RuntimeError("Select the existing link range first.")
            options["_recheck"] = job["link_window"]
        else:
            options["_checkpoint"] = checkpoint
        _, items = _collections()
        items.delete_many({"job_id": job["job_id"], "kind": "filebot"})
        result = asyncio.run(run_ids(
            source_destination,
            message_ids,
            status,
            payload_callback=persist_payload, cfg=options,
        ))
        _check_cancel(uid)
        generated_ids = result[4] if isinstance(result, (list, tuple)) and len(result) > 4 else []
        if len(generated_ids) != expected:
            raise RuntimeError("File Bot generated {} of {} expected links.".format(len(generated_ids), expected))
        _map_filebot_payloads(job, expected)
    except _AutoCancelled:
        raise
    except Exception as exc:
        from features.anime_autolinks import connection_failure
        if connection_failure(exc):
            return _pause_connection(tg, job, "filebots_ready")
        job["step"] = "filebots_interrupted"
        job["last_error"] = str(exc)[:1800]
        print(f"AUTO FILE BOT ERROR job={job['job_id']} {type(exc).__name__}: {str(exc)[:240]}", flush=True)
        _save_job(job)
        _panel(
            tg, job,
            "AUTO · FILE BOT STAGE INTERRUPTED\n\n" + job["last_error"] +
            "\n\nRetry reads existing links. Regenerate resends files only after confirmation.",
            _link_options(),
        )
        return False
    job["step"] = "delivery"
    job["filebot_generated"] = expected
    if not _save_job(job):
        raise RuntimeError("File Bot links were generated, but the delivery stage checkpoint could not be saved.")
    return True


def _delivery_record(job, destination, part):
    return _get_item(job["job_id"], _delivery_key(job["job_id"], destination, part))


def _save_delivery(job, destination, part, message_id):
    return _put_item(
        job["job_id"],
        _delivery_key(job["job_id"], destination, part),
        {
            "kind": "delivery",
            "destination_id": int(destination),
            "part": str(part),
            "message_id": int(message_id),
            "sent": True,
        },
    )


def _pin_final(tg, job, destination, part, message_id=None):
    first = int(job.get("first_episode") or 1)
    if first == 1:
        preferred = "starter-season" if _settings(job)["season_heading_enabled"] else "starter-details"
    else:
        suffix = "episode-number" if _settings(job)["episode_heading_enabled"] else "anime-template"
        preferred = f"{first}:{suffix}"
    if part != preferred or str(destination) in job.get("first_delivery_ids", {}):
        return
    if not message_id:
        message_id = (_delivery_record(job, destination, part) or {}).get("message_id")
    if delivery_pin.first(tg, job, destination, message_id) is not None:
        _save_job(job)



def _deliver_post(tg, job, destination, part, post, ordinal):
    uid = int(job["uid"])
    _check_cancel(uid)
    if not _claim(job, _delivery_key(job["job_id"], destination, part), "delivery"):
        _pin_final(tg, job, destination, part)
        return True
    key = _delivery_key(job["job_id"], destination, part)
    with telegram_limits.operation(lambda: _check_cancel(uid), _wait_checkpoint(job, key)):
        if "_extra" in post:
            result = tg(*policy.extra_request(int(destination), post["_extra"]))
        else:
            result = anime._send_post_with_retry(tg, int(destination), post, int(ordinal), 0)
    if not isinstance(result, dict) or not result.get("ok"):
        raise _AutoUncertainDelivery(
            "Final /anime delivery failed at {} / destination {}: {}".format(
                part, destination, (result or {}).get("description") or "Telegram error"
            )
        )
    message_id = int((result.get("result") or {}).get("message_id") or 0)
    if not message_id:
        raise _AutoUncertainDelivery(
            "Telegram accepted {} but returned no Message ID. Delivery is paused to avoid duplicates.".format(part)
        )
    if not _save_delivery(job, destination, part, message_id):
        raise _AutoUncertainDelivery(
            "{} was delivered, but its temporary checkpoint could not be saved. Do not replay automatically.".format(part)
        )
    _pin_final(tg, job, destination, part, message_id)
    return True


def _deliver_details_copy(tg, job, destination):
    part = "starter-details"
    uid = int(job["uid"])
    _check_cancel(uid)
    if not _claim(job, _delivery_key(job["job_id"], destination, part), "delivery"):
        _pin_final(tg, job, destination, part)
        return True
    key = _delivery_key(job["job_id"], destination, part)
    with telegram_limits.operation(lambda: _check_cancel(uid), _wait_checkpoint(job, key)):
        details = job.get("details_payload")
        if details:
            method = "sendPhoto" if "photo" in details else "sendDocument"
            result = change._telegram_with_retry(tg, method, dict(details, chat_id=int(destination)))
        else:
            # Pre-upgrade tasks still reference their original DM.
            result = change._telegram_with_retry(tg, "copyMessage", {
                "chat_id": int(destination), "from_chat_id": uid,
                "message_id": int(job["details_message_id"]),
            })
    if not result.get("ok"):
        raise _AutoUncertainDelivery("Original Season Details copy failed for destination {}: {}".format(
            destination, result.get("description") or "Telegram error"
        ))
    message_id = int((result.get("result") or {}).get("message_id") or 0)
    if not message_id:
        raise _AutoUncertainDelivery("Season Details copied without a returned Message ID.")
    if not _save_delivery(job, destination, part, message_id):
        raise _AutoUncertainDelivery("Season Details was copied but its checkpoint could not be saved.")
    _pin_final(tg, job, destination, part, message_id)
    return True


def _run_delivery(tg, job):
    uid = int(job["uid"])
    artifacts = _caption_artifacts(job)
    configuration = job.get("configuration") or {}
    destinations = list(configuration.get("anime_destinations") or [])
    if not destinations:
        raise RuntimeError("Existing /anime final destinations are unavailable.")
    season_starter = int(job["first_episode"]) == 1
    cfg = _settings(job)

    def extras(key, legacy):
        # Older in-flight jobs retain their original receipt keys and file IDs.
        if not job.get("auto_settings") or isinstance(cfg[key], dict):
            file_id = configuration.get(legacy)
            return [{"sticker": [{"file_id": file_id}]}] if file_id else []
        return [{"_extra": item} for item in cfg[key]]

    season_items = extras("season_sticker", "sticker_one")
    episode_items = extras("episode_sticker", "sticker_two")
    button_template = (job.get("shared_html") or {}).get("buttons") or _caption_fake_buttons()
    if not button_template:
        raise RuntimeError("The current /caption quality-button template was not injected.")
    job["step"] = "delivery"
    if not _save_job(job):
        raise RuntimeError("Could not save the final delivery checkpoint.")
    sequence = (["Episode Number"] if cfg["episode_heading_enabled"] else [])
    poster = "Custom poster" if cfg["poster_caption"] else "/caption Format 3"
    sequence.append(f"{poster} + {len(cfg['qualities'])} buttons")
    sequence.extend("Extra " + str(i + 1) for i in range(len(episode_items)))
    target = ("configured /anime destination" if destinations == list(anime._FIXED_DESTINATIONS)
              else "selected /auto destinations")
    _panel(tg, job, f"AUTO · FINAL ANIME DELIVERY\nPosting in ascending Episode order to the {target}…")
    start = int(job["first_episode"])
    end = int(job["last_episode"])
    total = end - start + 1
    for destination in destinations:
        destination = int(destination)
        if season_starter:
            _check_cancel(uid)
            if cfg["season_heading_enabled"]:
                post = {"text": artifacts["season_text"], "entities": artifacts["season_entities"]}
                if (cfg["season_heading"] or {}).get("buttons"):
                    post["reply_markup"] = {"inline_keyboard": cfg["season_heading"]["buttons"]}
                _deliver_post(tg, job, destination, "starter-season", post, 1)
            _deliver_details_copy(tg, job, destination)
            for i, post in enumerate(season_items):
                part = f"season-extra-{i}" if "_extra" in post else "starter-sticker"
                _deliver_post(tg, job, destination, part, post, 1)
        for position, episode in enumerate(range(start, end + 1), 1):
            _check_cancel(uid)
            links = {}
            for quality in _keys(job):
                record = _get_item(
                    job["job_id"],
                    "{}:link:{}:{}".format(job["job_id"], int(episode), quality),
                )
                if not record or not record.get("url"):
                    raise RuntimeError("Episode {} {} File Bot URL is missing.".format(episode, quality))
                links[quality] = str(record["url"])
            rows = policy.button_rows(cfg, button_template, links)
            rows.extend((cfg["poster_caption"] or {}).get("buttons", []))
            markup = {"inline_keyboard": rows}
            episode_post = {
                "text": artifacts["episode_text"],
                "entities": copy.deepcopy(artifacts["episode_entities"]),
            }
            details_post = {
                "photo": [{"file_id": cfg["poster_photo"] or job["cover_id"]}],
                "caption": artifacts["anime_text"],
                "caption_entities": copy.deepcopy(artifacts["anime_entities"]),
                "reply_markup": markup,
            }
            if cfg["caption_above"]:
                details_post["show_caption_above_media"] = True
            if cfg["episode_heading_enabled"]:
                if (cfg["episode_heading"] or {}).get("buttons"):
                    episode_post["reply_markup"] = {"inline_keyboard": cfg["episode_heading"]["buttons"]}
                _deliver_post(tg, job, destination, f"{episode}:episode-number", episode_post, position)
            _deliver_post(tg, job, destination, f"{episode}:anime-template", details_post, position)
            for i, post in enumerate(episode_items):
                part = f"{episode}:extra-{i}" if "_extra" in post else f"{episode}:template-sticker"
                _deliver_post(tg, job, destination, part, post, position)
            if position % cfg["episode_progress"] == 0 or position == total:
                _panel(
                    tg, job,
                    "AUTO · FINAL ANIME DELIVERY\nDestination: {}\nEpisodes delivered: {}/{}\nCurrent episode: {}\nOrder: {}.".format(
                        destination, position, total, episode, " → ".join(sequence)
                    ),
                )
    return True


def _caption_fake_buttons():
    return copy.deepcopy(_CAPTION_BUTTONS) if isinstance(_CAPTION_BUTTONS, dict) else None


def _next_task(tg, uid, start=False):
    _check_cancel(uid)
    saved = _active_jobs(uid)
    if not saved:
        return None
    # A stopped scan is a barrier until the owner repairs, retries or explicitly skips it.
    blocked = next((j for j in saved if j["step"] not in {"queued", "filebots_ready"}), None)
    if blocked:
        _STATES[uid] = blocked["job_id"]
        # Older queues can contain several interrupted tasks. Surface the next
        # one even when it needs a helper or delivery decision, never replay it.
        print(f"AUTO QUEUE BLOCKED task={blocked.get('queue_index')} step={blocked['step']}", flush=True)
        _recovery_panel(tg, blocked)
        return None
    queued = next((j for j in saved if j["step"] == "queued"), None)
    if queued:
        if _advance_queue(tg, queued, start=start):
            print(f"AUTO CHANGE QUEUE job={queued['job_id']}", flush=True)
            return queued
        return None
    # Every remaining job has durable /change receipts. Publish in original queue order.
    ready = saved[0]
    _STATES[uid] = ready["job_id"]
    if start:
        _start_worker(tg, ready)
    return ready



def _migrate_details(tg, job):
    """Upgrade pre-snapshot jobs when they resume. Keep copyMessage on failure."""
    mid = job.get("details_message_id")
    if not mid or job.get("details_payload"):
        return
    uid = int(job["uid"])
    try:
        original, error = change._inspect_change_source_message(tg, uid, mid, uid)
        cover = change._cover_id(original or {})
        if not error and cover and original.get("caption"):
            payload = _details_payload(original, cover)
            jobs, _ = _collections()
            guard = {"uid": uid, "_id": job["job_id"], "status": "active", "details_message_id": mid}
            update = {"details_payload": payload, "details_message_id": None}
            if jobs.update_one(guard, {"$set": update}).matched_count:
                job.update(update)
                _delete_input(tg, uid, mid)
    except Exception as exc:
        print(f"AUTO DETAILS MIGRATION DEFERRED: {type(exc).__name__}", flush=True)


def _run_job(tg, job):
    uid = int(job["uid"])
    try:
        migrated = set()
        while True:
            _check_cancel(uid)
            if job["job_id"] not in migrated:
                _migrate_details(tg, job)
                migrated.add(job["job_id"])
            step = str(job.get("step") or "")
            print(f"AUTO STAGE job={job['job_id']} task={job.get('queue_index')} step={step}", flush=True)
            if step == "scanning":
                try:
                    if job.get("needs_preflight"):
                        checked = _validate_configuration(tg, _settings(job))
                        if not _save_job(job, configuration=checked, needs_preflight=False):
                            return
                    if job.get("convert_document_cover"):
                        converted = _photo_cover(tg, uid, job["details_payload"], job["cover_id"])
                        if not _save_job(job, cover_id=str(converted), convert_document_cover=False):
                            return
                    scanned = _scan_range(tg, job)
                except _AutoCancelled:
                    raise
                except Exception as exc:
                    from features.anime_autolinks import connection_failure
                    if job.get("needs_preflight") and connection_failure(exc):
                        return _pause_connection(tg, job, "scanning")
                    # No publishing has begun. Preserve the task for an explicit retry.
                    if job.get("step") not in {"scanning", "scan_failed", "missing"}:
                        raise
                    if not _save_job(job, step="scan_failed", last_error=str(exc)[:1500]):
                        raise
                    scanned = False
                    _panel(tg, job, "AUTO · SCAN BLOCKED\n" + job["last_error"], [_scan_actions()])
                if not scanned:
                    print(f"AUTO QUEUE PAUSED job={job['job_id']} step={job['step']}", flush=True)
                    return
                continue
            if step == "change":
                with telegram_limits.operation(lambda: _check_cancel(uid)):
                    if not _run_change(tg, job):
                        return
                continue
            if step == "filebots_ready":
                following = _next_task(tg, uid)
                if not following:
                    return
                job = following
                if job["step"] == "scanning":
                    continue
                with telegram_limits.operation(lambda: _check_cancel(uid)):
                    if not _run_filebots(tg, job):
                        return
                continue
            if step == "filebots_started":
                raise RuntimeError("File Bot generation is marked as already started; automatic replay is unsafe.")
            if step == "delivery":
                _run_delivery(tg, job)
                _check_cancel(uid)
                notice = "✨ Posted episodes {}–{} in order.".format(
                    job.get("first_episode", "?"), job.get("last_episode", "?"))
                remaining = [j for j in _active_jobs(uid) if j["job_id"] != job["job_id"]]
                if remaining:
                    waiting = sum(j["step"] in _SCAN_STOPS for j in remaining)
                    notice += f"\nQueue: {len(remaining) - waiting} pending · {waiting} need attention."
                else:
                    notice += "\nAll tasks in the queue have finished."
                print(f"AUTO TASK DELIVERED job={job['job_id']} remaining={len(remaining)}", flush=True)
                if job.get("pin_failures"):
                    notice += "\nPin failed in " + ", ".join(job["pin_failures"]) + ". Check pin permissions."
                if not _save_job(job, step="completed", status="completed", report_text=notice, reported=False):
                    job.update(status="active", step="delivery")
                    raise RuntimeError("Could not checkpoint completion. Resume to verify delivery receipts.")
                _archive(tg, job, notice)
                if not remaining:
                    _finish_queue(tg, uid)
                _check_cancel(uid)
                following = _next_task(tg, uid)
                if not following:
                    return
                job = following
                continue
            return
    except _AutoCancelled:
        _finish_panel(tg, job, "Operation cancelled. Temporary job data is being deleted.")
        if _cleanup_job(uid, job["job_id"]):
            _delete_input(tg, uid, job.get("details_message_id"))
    except _AutoUncertainDelivery as exc:
        job["step"] = "delivery_uncertain"
        job["last_error"] = str(exc)[:1800]
        _save_job(job)
        pending = _pending_copy(job)
        if pending:
            _copy_check(tg, job, pending)
            return
        _panel(
            tg, job,
            "AUTO · DELIVERY CHECK REQUIRED\n\n" + job["last_error"] +
            "\n\nAutomatic replay is blocked to prevent duplicate posts. Check the last destination message before cancelling this temporary job.",
            [[{"text": "CANCEL TEMPORARY JOB", "callback_data": "auto:cancel"}]],
        )
    except Exception as exc:
        print(f"AUTO PIPELINE ERROR uid={uid} job={job.get('job_id')}: {type(exc).__name__}: {exc}", flush=True)
        if job.get("step") == "scanning":
            job["step"] = "scan_failed"
        job["last_error"] = "{}: {}".format(type(exc).__name__, exc)[:2200]
        _save_job(job)
        if job.get("step") in {"change_uncertain", "filebots_started", "filebots_interrupted", "delivery_uncertain"}:
            rows = [[{"text": "CANCEL TEMPORARY JOB", "callback_data": "auto:cancel"}]]
        elif job["step"] == "scan_failed":
            rows = [_scan_actions()]
        else:
            rows = [
                [{"text": "RESUME", "callback_data": "auto:resume"}],
                [{"text": "CANCEL", "callback_data": "auto:cancel"}],
            ]
            if job["step"] in {"change", "delivery", "filebots_ready"}:
                rows.append([_action("Skip This Task", "omit")])
        _panel(tg, job, "AUTO · PAUSED\n\n" + job["last_error"], rows)
    finally:
        with _LOCK:
            cancelled = uid in _CANCEL_REQUESTED
            _RUNNING.discard(uid)
            _CANCEL_REQUESTED.discard(uid)
        if cancelled:
            jobs, _ = _collections()
            for stale in list(jobs.find({"uid": uid, "status": "cleanup_pending"})):
                _cleanup_job(uid, stale["_id"])


def _start_worker(tg, job):
    uid = int(job["uid"])
    with _LOCK:
        if uid in _RUNNING or job.get("cancel_requested") or uid in _CANCEL_REQUESTED:
            return False
        _RUNNING.add(uid)
        _CANCEL_REQUESTED.discard(uid)
    threading.Thread(
        target=_run_job,
        args=(tg, job),
        daemon=True,
        name="auto-pipeline-{}".format(uid),
    ).start()
    return True


def _archive(tg, job, notice):
    """Keep a durable report until the entire owner's queue is done."""
    jobs, _ = _collections()
    uid = int(job["uid"])
    key = {"_id": job["job_id"], "uid": uid, "status": "completed"}
    try:
        report = _finish_panel(tg, job, notice)
        if report.get("ok") or "message is not modified" in str(report.get("description")).lower():
            jobs.update_one(key, {"$set": {"reported": True}})
        else:
            print(f"AUTO REPORT PENDING job={job['job_id']}", flush=True)
    except Exception as exc:
        print(f"AUTO REPORT PENDING job={job['job_id']}: {type(exc).__name__}", flush=True)


def _finish_queue(tg, uid):
    jobs, _ = _collections()
    if jobs is None or _active_jobs(uid):
        return
    done = list(jobs.find({"uid": int(uid), "status": "completed"}))
    if not done:
        return
    for task in done:
        if not task.get("reported"):
            _archive(tg, task, task["report_text"])
    if any(not task.get("reported") for task in jobs.find({"uid": int(uid), "status": "completed"})):
        return
    for task in done:
        if _cleanup_job(uid, task["job_id"]):
            _delete_input(tg, uid, task.get("details_message_id"))


def clear_saved(tg, uid):
    """Fence an in-flight worker and remove only this owner's temporary Auto records."""
    jobs, _ = _collections()
    if jobs is None:
        return
    uid = int(uid)
    with _LOCK:
        running = uid in _RUNNING
        if running:
            _CANCEL_REQUESTED.add(uid)
        _STATES.pop(uid, None)
    for task in list(jobs.find({"uid": uid})):
        if running and task["status"] == "active" and task["step"] != "queued":
            jobs.update_one({"_id": task["_id"], "uid": uid},
                            {"$set": {"cancel_requested": True, "status": "cleanup_pending"}})
        elif _cleanup_job(uid, task["job_id"]):
            _delete_input(tg, uid, task.get("details_message_id"))


def _cancel(tg, uid, job):
    clear_saved(tg, uid)
    _finish_panel(tg, job, "Auto queue cancelled. Temporary tasks removed.")


def _details_payload(msg, cover_id):
    kind = "photo" if msg.get("photo") else "document"
    payload = {kind: str(cover_id), "caption": _message_text(msg)}
    for key in ("caption_entities", "has_spoiler", "show_caption_above_media"):
        if msg.get(key):
            payload[key] = copy.deepcopy(msg[key])
    if msg.get("has_media_spoiler"):
        payload["has_spoiler"] = True
    return payload



def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""

    if command == "/auto":
        if not _admin_ok(msg, is_admin, admin_ids):
            if str(chat.get("type") or "") == "private":
                tg("sendMessage", {"chat_id": cid, "text": "Only configured admins can use /auto."})
            return True
        existing = _load_job(uid)
        if uid in _RUNNING:
            tg("sendMessage", {"chat_id": uid, "text": "The /auto queue is already running."})
            _delete_input(tg, cid, mid)
            return True
        if existing and existing["step"] not in _DRAFT_STEPS:
            # A fresh command needs a new response before the router retires old panels.
            old_panel = existing.get("panel_message_id")
            existing["panel_message_id"] = 0
            if existing["step"] == "queued":
                result = _queue_controls(tg, existing)
            else:
                result = _recovery_panel(tg, existing)
            if result and result.get("ok") and existing.get("panel_message_id") != old_panel:
                _delete_input(tg, uid, old_panel)
            _delete_input(tg, cid, mid)
            return True
        jobs, items = _collections()
        if jobs is None or items is None:
            tg("sendMessage", {"chat_id": cid, "text": "MongoDB temporary storage is unavailable. /auto was not started."})
            _delete_input(tg, cid, mid)
            return True
        if existing:
            # Replace only the unfinished input slot, never earlier queued seasons.
            # Keep the old draft intact if Telegram rejects the new prompt.
            opened = tg("sendMessage", {"chat_id": uid, "text": _FIRST_PROMPT})
            panel_id = int((opened.get("result") or {}).get("message_id") or 0)
            if not opened.get("ok") or not panel_id:
                return True
            guard = {"_id": existing["_id"], "uid": uid, "status": "active",
                     "step": existing["step"], "panel_message_id": existing["panel_message_id"],
                     "cancel_requested": {"$ne": True}}
            now = datetime.now(timezone.utc)
            fresh = {"_id": existing["_id"], "job_id": existing["job_id"], "uid": uid,
                     "queue_index": existing.get("queue_index", 1), "step": "first",
                     "status": "active", "created_at": now, "updated_at": now,
                     "panel_message_id": panel_id, "draft_boot": _DRAFT_BOOT}
            if jobs.replace_one(guard, fresh).matched_count:
                # The command router protected this ID while it was still the active task.
                if existing["panel_message_id"] != panel_id:
                    _delete_input(tg, uid, existing["panel_message_id"])
            else:
                tg("editMessageText", {"chat_id": uid, "message_id": panel_id,
                                       "text": "The Auto task changed. Check the current task before continuing."})
            _delete_input(tg, cid, mid)
            return True
        job_id = secrets.token_hex(12)
        job = {
            "job_id": job_id,
            "uid": int(uid),
            "queue_index": 1,
            "draft_boot": _DRAFT_BOOT,
            "status": "active",
            "step": "first",
            "created_at": datetime.now(timezone.utc),
            "panel_message_id": 0,
        }
        if not _save_job(job):
            tg("sendMessage", {"chat_id": cid, "text": "Could not create temporary /auto job storage. Try again after checking MongoDB."})
            return True
        _STATES[int(uid)] = job_id
        _panel(tg, job, _FIRST_PROMPT)
        _delete_input(tg, cid, mid)
        return True

    job = _load_job(uid)
    if not job:
        return False
    if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
        return True
    if command == "/cancel" or text.casefold() == "cancel":
        _cancel(tg, uid, job)
        _delete_input(tg, cid, mid)
        return True
    if command:
        return False

    if job["step"] in _LINK_ERRORS and job.get("await_bounds") and uid not in _RUNNING and cid == uid:
        _accept_link_bounds(tg, job, msg)
        return True
    check = job.get("copy_check")
    if check and check[3] and uid not in _RUNNING and cid == uid:
        pending = _pending_copy(job)
        if pending and pending[0] == check[0]:
            _verify_copy(tg, job, msg, pending)
            return True

    resolved_first = None
    if job.get("step") == "queued":
        if text.casefold() == "start":
            _begin_queue(tg, uid)
            _delete_input(tg, cid, mid)
            return True
        if _queue_count(uid) >= 100:
            _queue_controls(tg, job)
            return True
        source_chat, source_id = change._forwarded_source_message(msg, tg)
        if not source_chat or not source_id:
            _panel(tg, job, "Forward the next FIRST video or tap Start on the saved task.")
            return True
        resolved_first = (source_chat, source_id)
        previous = job
        job = {"job_id": secrets.token_hex(12), "uid": uid, "status": "active",
               "step": "first", "draft_boot": _DRAFT_BOOT, "queue_index": int(previous.get("queue_index", 1)) + 1,
               "created_at": datetime.now(timezone.utc), "panel_message_id": 0}
        if not _save_job(job):
            _panel(tg, previous, "Could not register the new task. The saved queue is unchanged.")
            return True
        _STATES[uid] = job["job_id"]
        tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": previous["panel_message_id"],
                                      "reply_markup": {"inline_keyboard": []}})

    if job.get("step") == "first":
        source_chat, source_id = resolved_first or change._forwarded_source_message(msg, tg)
        if not source_chat or not source_id:
            _panel(tg, job, "Could not resolve the FIRST source message. Forward it from its original channel or paste its Telegram link.")
            _delete_input(tg, cid, mid)
            return True
        job["source_chat_id"] = int(source_chat)
        job["first_id"] = int(source_id)
        if not _save_job(job, step="last"):
            _panel(tg, job, "Could not save the range. Please resend this message.")
            return True
        _panel(
            tg, job,
            f"AUTO · STEP 2/3\nFIRST saved: message {source_id}.\nForward the LAST video from the same channel (any labelled quality), or send its Telegram link.",
        )
        _delete_input(tg, cid, mid)
        return True

    if job.get("step") == "last":
        source_chat, source_id = change._forwarded_source_message(msg, tg)
        if not source_chat or not source_id:
            _panel(tg, job, "Could not resolve the LAST source message. Forward it or paste its Telegram link.")
            _delete_input(tg, cid, mid)
            return True
        if int(source_chat) != int(job.get("source_chat_id") or 0):
            _panel(tg, job, "FIRST and LAST messages must be from the SAME source channel. Send the correct LAST message.")
            _delete_input(tg, cid, mid)
            return True
        if int(source_id) < int(job.get("first_id") or 0):
            _panel(tg, job, "LAST message ID is earlier than FIRST. Send the correct LAST message.")
            _delete_input(tg, cid, mid)
            return True
        if int(source_id) - int(job["first_id"]) + 1 > 10000:
            _panel(tg, job, "Maximum source range is 10,000 message IDs. Select a smaller range.")
            _delete_input(tg, cid, mid)
            return True
        job["last_id"] = int(source_id)
        if not _save_job(job, step="details"):
            _panel(tg, job, "Could not save the range. Please resend this message.")
            return True
        _panel(
            tg, job,
            "AUTO · STEP 3/3\nFIRST and LAST saved.\nNow send the ORIGINAL Season Details post (the exact post with the Anime cover image and all details). It will be copied unchanged to the existing /anime destination only when Episode 1 is included.",
        )
        _delete_input(tg, cid, mid)
        return True

    if job.get("step") == "details":
        raw = _message_text(msg)
        if not raw.strip():
            _panel(tg, job, "Season Details post needs its original text/caption. Send the original post with the cover image.")
            return True
        if not (_CAPTION_PARSE and _CAPTION_BUILD and _CAPTION_ESCAPE):
            _panel(tg, job, "/caption format engine is unavailable. The existing /caption functions were not registered.")
            return True
        parsed, error = _CAPTION_PARSE(raw)
        if error:
            _panel(tg, job, "Season Details could not be read by the current /caption parser:\n" + str(error))
            return True
        cover_id = change._cover_id(msg)
        if not cover_id:
            _panel(tg, job, "The original Season Details post must include its cover as a Telegram Photo or supported image Document. Send it again with the image.")
            return True
        try:
            _CAPTION_BUILD(parsed)
            if int(parsed.get("season") or 0) <= 0:
                raise ValueError("A valid Season number is required in the original details.")
        except Exception as exc:
            _panel(tg, job, "Season Details validation failed: " + str(exc))
            return True
        job["details_payload"] = _details_payload(msg, cover_id)
        job["cover_id"] = str(cover_id)
        job["convert_document_cover"] = bool(msg.get("document") and not msg.get("photo"))
        job["anime_name"] = str(parsed.get("title") or "").strip()
        job["parsed_details"] = parsed
        try:
            doc = policy.load(_SETTINGS, snapshot=True)
            cfg = copy.deepcopy(doc["settings"])
            if not doc["revision"]:
                policy.validate(cfg, saved=doc["settings"])
            # Queue only an immutable policy snapshot on the input path.
            job["configuration"] = {"change_destinations": list(cfg["processing"]),
                                    "anime_destinations": list(cfg["delivery"])}
            job["needs_preflight"] = True
            job["auto_settings"] = cfg
            job["settings_revision"] = doc["revision"]
            job["shared_html"] = _shared_html(parsed, cfg)
        except Exception as exc:
            job["step"] = "configuration_failed"
            job["last_error"] = str(exc)
            _save_job(job)
            _panel(tg, job, "AUTO · CONFIGURATION BLOCKED\n\n" + str(exc)[:2200],
                   [[_action("Retry Setup", "resume")], [_action("Remove All Saved Tasks", "remove")]])
            return True
        if not _save_job(job, step="queued"):
            _panel(tg, job, "Could not save this task. Send the details again.")
            return True
        _queue_controls(tg, job)
        _delete_input(tg, uid, mid)
        return True

    if job.get("step") == "missing_input":
        error = _scan_extra_message(tg, job, msg)
        if error:
            _panel(tg, job, "Missing quality was not added:\n" + error + "\n\nSend the correct missing source video.", [_scan_actions()])
            _delete_input(tg, cid, mid)
            return True
        missing, duplicates = _missing_qualities(job)
        _delete_input(tg, cid, mid)
        if duplicates:
            _panel(tg, job, "Duplicate quality detected. Cancel this job rather than processing an ambiguous Episode.")
            return True
        if missing:
            preview = "\n".join(
                "Episode {}: {}".format(episode, ", ".join(qualities))
                for episode, qualities in missing[:30]
            )
            _panel(
                tg, job,
                "Missing quality saved.\n\nStill missing:\n" + preview +
                "\n\nSend the next missing source video. Processing starts automatically when complete.",
                [_scan_actions()],
            )
            return True
        job["step"] = "change"
        _save_job(job)
        _panel(tg, job, "All missing qualities are now present. Starting automatic /change processing.")
        _start_worker(tg, job)
        return True
    return True


_SCAN_STOPS = {"scan_failed", "missing", "missing_input"}
_UNSAFE_REPLAY = {"change_uncertain", "filebots_started", "filebots_interrupted", "delivery_uncertain"}
_INPUT_STEPS = {
    "first": "Forward the first video or send its Telegram link.",
    "last": "Forward the last video from the same channel or send its link.",
    "details": "Send the original Season Details post with its cover.",
    "configuration_failed": "Correct /auto_settings, then send the Season Details post again.",
}


def _action(label, action):
    return {"text": label, "callback_data": "auto:" + action}


def _scan_actions():
    return [_action("Retry Scan", "retry"), _action("Skip This Task", "skip")]


_LINK_ERRORS = {"filebots_started", "filebots_interrupted"}


def _link_options():
    return [[_action("Retry Existing Links", "recheck")],
            [_action("Select Link Range", "bounds"), _action("Regenerate", "regen")],
            [_action("Skip This Task", "omit")]]


def _link_bounds_text(job, notice=""):
    first = job.get("link_first_input")
    channel = _settings(job)["links_channel"]
    instruction = (f"First post saved (ID {first}). Now forward the LAST generated post "
                   "or paste its Telegram post link." if first else
                   "Forward the FIRST generated post or paste its Telegram post link. "
                   "Then send the LAST generated post.")
    return (f"AUTO · EXISTING LINKS\n{instruction}\n\n"
            f"Use only this task's posts from links channel {channel}. "
            "You can also send both numeric IDs together, e.g. 501 536. "
            "No files will be sent." + ("\n\n" + notice if notice else ""))


def _accept_link_bounds(tg, job, msg):
    """Resolve original channel IDs, keeping the first boundary durable."""
    uid = int(job["uid"])
    text = str(msg.get("text") or "").strip()
    rows = [[_action("Back", "back")]]
    forwarded = msg.get("forward_origin") or msg.get("forward_from_chat") or msg.get("forward_from")
    pair = None if forwarded else re.fullmatch(r"(\d{1,10})[ ,\-]+(\d{1,10})", text)
    if pair:
        first, last = map(int, pair.groups())
    else:
        channel, post_id = change._forwarded_source_message(msg, tg)
        if not post_id or channel != int(_settings(job)["links_channel"]):
            _panel(tg, job, _link_bounds_text(job, "Use a forwarded post or post link from the configured links channel."), rows)
            return
        if not 0 < post_id <= 9999999999:
            _panel(tg, job, _link_bounds_text(job, "Invalid post ID. Try again."), rows)
            return
        first = job.get("link_first_input")
        if not first:
            if _save_job(job, link_first_input=int(post_id)):
                _delete_input(tg, uid, msg.get("message_id"))
                _panel(tg, job, _link_bounds_text(job), rows)
            else:
                _panel(tg, job, _link_bounds_text(job, "Could not save the first post. Try again."), rows)
            return
        last = int(post_id)
        if last == first:
            _panel(tg, job, _link_bounds_text(job, "The first post is already saved. Send the last post, or use an explicit numeric pair for a single-post range."), rows)
            return
    if not 0 < first <= last < first + 20000:
        _panel(tg, job, _link_bounds_text(job, "Invalid range: the last ID must be at least the first ID, within 20,000 posts."), rows)
        return
    window = dict(job.get("link_window") or {}, bounds=[first, last])
    if _save_job(job, step="filebots_ready", link_window=window, recheck=True,
                 await_bounds=False, link_first_input=None, last_error=""):
        _delete_input(tg, uid, msg.get("message_id"))
        _start_worker(tg, job)
    else:
        tg("sendMessage", {"chat_id": uid, "text": "Could not save the link range. Reopen /auto and try again."})


def _error_action(tg, job, data):
    uid = int(job["uid"])
    step = job["step"]
    if data == "auto:back":
        if job.get("decision") or job.get("await_bounds"):
            _save_job(job, decision=None, await_bounds=False, link_first_input=None)
        return False
    if data.startswith("auto:agree:"):
        decision = job.get("decision")
        if not decision or decision[1:] != [step, data.split(":")[-1]]:
            return True
        action = decision[0]
        if action == "omit":
            notice = "Task skipped. Already sent messages were kept."
            if _save_job(job, step="skipped", status="completed", decision=None,
                         report_text=notice, reported=False):
                _archive(tg, job, notice)
                _finish_queue(tg, uid)
                _next_task(tg, uid, start=True)
        elif action == "regen" and step in _LINK_ERRORS:
            if _save_job(job, step="filebots_ready", decision=None, recheck=False,
                         await_bounds=False, link_first_input=None, link_window=None, mt_progress=None, last_error=""):
                _start_worker(tg, job)
        elif action == "redeliver" and step == "delivery_uncertain":
            _, items = _collections()
            pending = list(_iter_items(job["job_id"], {"kind": "pending", "operation": "delivery"}))
            if len(pending) != 1:
                return True
            guard = {"_id": pending[0]["_id"], "job_id": job["job_id"], "kind": "pending", "operation": "delivery"}
            if items.update_one(guard, {"$set": {"kind": "retry_authorized"}}).matched_count:
                if _save_job(job, step="delivery", decision=None, last_error=""):
                    _start_worker(tg, job)
        return True
    if data == "auto:omit" or (data == "auto:regen" and step in _LINK_ERRORS) or (
            data == "auto:redeliver" and step == "delivery_uncertain"):
        if step in {"queued", "first", "last", "details"}:
            return True
        action = data.split(":")[1]
        token = secrets.token_hex(6)
        warning = {"omit": "Skip only this task? Existing posts will remain.",
                   "regen": "Send all processed files to the helpers again? This may create duplicate links.",
                   "redeliver": "Check the destination first. Retry only if this post is missing."}[action]
        if action == "redeliver":
            pending = list(_iter_items(job["job_id"], {"kind": "pending", "operation": "delivery"}))
            if len(pending) != 1:
                return True
            warning += "\nDestination and part: " + pending[0]["_id"].split(":delivery:")[-1]
        if _save_job(job, decision=[action, step, token], await_bounds=False, link_first_input=None):
            _panel(tg, job, "AUTO · CONFIRM\n" + warning,
                   [[_action("Confirm", "agree:" + token)], [_action("Back", "back")]])
        return True
    if step not in _LINK_ERRORS or data not in {"auto:recheck", "auto:bounds"}:
        return False
    window = job.get("link_window") or {}
    if data == "auto:bounds" or job.get("await_bounds") or not window.get("bounds"):
        first = job.get("link_first_input") if job.get("await_bounds") and data != "auto:bounds" else None
        if _save_job(job, await_bounds=True, decision=None, link_first_input=first):
            _panel(tg, job, _link_bounds_text(job), [[_action("Back", "back")]])
    elif _save_job(job, step="filebots_ready", recheck=True, await_bounds=False, link_first_input=None, decision=None, last_error=""):
        _start_worker(tg, job)
    return True





def _pending_copy(job):
    if job["step"] not in {"delivery_uncertain", "change_uncertain"}:
        return None
    jid = job["job_id"]
    destinations = (job.get("configuration") or {}).get("change_destinations") or []
    for row in _iter_items(jid, {"kind": "pending", "operation": "processed"}):
        key = row["_id"]
        source, dest = map(int, key.rsplit(":", 2)[1:])
        if key != _processed_key(jid, source, dest) or dest not in map(int, destinations):
            continue
        item = _get_item(jid, _source_key(jid, source))
        if item:
            return key, dest, item
    return None


def _copy_check(tg, job, pending, notice="", confirm=False, accept=False):
    key, dest, item = pending
    uid = int(job["uid"])
    token = secrets.token_hex(6)
    job["copy_check"] = [key, token, confirm, accept]
    jobs, _ = _collections()
    if not jobs.update_one({"_id": job["job_id"], "uid": uid, "status": "active", "step": job["step"]},
                           {"$set": {"copy_check": job["copy_check"]}}).matched_count:
        return tg("sendMessage", {"chat_id": uid, "text": "Could not save the delivery check. Reopen /auto."})
    text = (f"AUTO · DELIVERY CHECK\nEpisode {item['episode']} · {item['quality']}p"
            f"\nSource {item['source_id']} → destination {dest}\n\n")
    if confirm:
        text += "Check the destination first. Resending an existing video will create a duplicate."
        rows = [[_action("Confirmed Missing · Retry", "send:" + token)], [_action("Back", "check:" + token)]]
    else:
        text += notice or "Check whether this video was posted. Other confirmed deliveries will be kept."
        rows = [[_action("Already Posted", "proof:" + token)], [_action("Not Posted", "absent:" + token)]]
    return _panel(tg, job, text, rows)


def _resolve_copy(tg, job, pending, mid=None):
    key, dest, item = pending
    uid = int(job["uid"])
    _, items = _collections()
    guard = {"_id": key, "job_id": job["job_id"], "kind": "pending", "operation": "processed"}
    values = {"kind": "retry_authorized"}
    if mid:
        values = dict(kind="processed", source_id=item["source_id"], destination_id=dest,
                      destination_message_id=mid, episode=item["episode"], quality=item["quality"],
                      quality_order=item["quality_order"])
    if not items.update_one(guard, {"$set": values}).matched_count:
        return
    job["copy_check"] = None
    following = _pending_copy(job)
    if following:
        _copy_check(tg, job, following)
    elif _save_job(job, step="change", last_error=""):
        _start_worker(tg, job)


def _verify_copy(tg, job, msg, pending):
    key, dest, item = pending
    chat, mid = change._forwarded_source_message(msg, tg)
    if chat == dest and mid and mid > 0:
        post, error = change._inspect_change_source_message(tg, dest, mid, job["uid"])
        if not error and post and change._change_message_is_video(post):
            found = _analyse_message(post, mid, job.get("auto_settings"))
            original = item["message"]
            def identity(message):
                return (message.get("video") or message.get("document") or {}).get("file_unique_id")
            same = identity(original) and identity(original) == identity(post)
            if (found["episode"] == item["episode"] and found["quality"] == item["quality"]
                    and (same or not identity(original))):
                _resolve_copy(tg, job, pending, mid)
                return
    _copy_check(tg, job, pending, "Could not verify this video. Forward the matching destination post or send its link.", accept=True)


def _recovery_panel(tg, job, *, startup=False):
    uid = int(job["uid"])
    saved = _active_jobs(uid)
    step = job["step"]
    lines = (["AUTO · RECOVERY", f"Saved tasks: {len(saved)}"] if startup else ["AUTO · TASK STATUS"])
    lines += [f"Current task: #{job.get('queue_index', 1)} · {job.get('anime_name') or 'New season'}",
             f"Stage: {step}"]
    waiting = [str(j.get("queue_index", "?")) for j in saved if j["step"] == "filebots_ready"]
    if waiting and step not in {"queued", "filebots_ready"}:
        lines.append("Change complete, waiting for links/delivery: #" + ", #".join(waiting[:20]))
        lines.append("Queue paused. Resolve the current task below to continue.")
    if step == "queued" and saved:
        lines[2] = "Saved queue: " + ", ".join(
            f"#{j.get('queue_index', 1)} {str(j.get('anime_name') or 'New season')[:60]}" for j in saved[:12])
        lines.append("Start with #" + str(saved[0].get("queue_index", 1)) + " and run the queue in order.")
    if job.get("first_id"):
        lines.append(f"Source: {job['first_id']}–{job.get('last_id', '?')}")
    if job.get("last_error"):
        lines.append(str(job["last_error"])[:900])
    rows = []
    if step == "mt_reconnect":
        rows.extend([[_action("Reconnect & Continue", "reconnect")], [_action("Skip This Task", "omit")]])
    elif step in _LINK_ERRORS:
        if job.get("await_bounds"):
            lines.append(_link_bounds_text(job))
        else:
            lines.append("Recheck the existing links or select their post range. Regenerate only if necessary.")
        rows.extend(_link_options())
    elif step in _UNSAFE_REPLAY:
        lines.append("Delivery may already have occurred. Automatic replay is blocked to avoid duplicates.")
    elif step == "scanning":
        rows.extend([[_action("Continue", "resume")], _scan_actions()])
    elif step in _SCAN_STOPS:
        if step in {"missing", "missing_input"}:
            rows.append([_action("Add Missing Quality", "missing:add")])
        rows.append(_scan_actions())
    else:
        lines.append(_INPUT_STEPS.get(step, "Continue from the last saved checkpoint."))
        if step in {"change", "delivery", "filebots_ready"}:
            rows.append([_action("Skip This Task", "omit")])
        rows.append([_action("Continue", "start" if step == "queued" else "resume")])
    rows.append([_action("Remove All Saved Tasks", "remove")])
    pending = _pending_copy(job)
    return _copy_check(tg, job, pending) if pending else _panel(tg, job, "\n".join(lines), rows)


def _scan_action(tg, job, action):
    uid = int(job["uid"])
    if job["step"] not in _SCAN_STOPS | {"scanning"}:
        return
    jobs, _ = _collections()
    guard = {"_id": job["_id"], "uid": uid, "status": "active", "step": job["step"],
             "panel_message_id": job["panel_message_id"], "cancel_requested": {"$ne": True}}
    if action == "auto:retry":
        # Restart from the original boundaries, including all earlier batches.
        reset = dict(step="scanning", scan_done=0, scan_sources=0, scan_ignored=0,
                     bad_source_ids=[], repairable_scan=True,
                     scan_mode="", scan_gap=None, scan_issues=[], last_error="", missing_count=0,
                     first_episode=None, last_episode=None, first_episode_display="", last_episode_display="")
        if jobs.update_one(guard, {"$set": reset}).matched_count:
            job.update(reset)
            _start_worker(tg, job)
        return
    notice = "Skipped this task. No videos were processed."
    if not jobs.update_one(guard, {"$set": {"status": "completed", "step": "skipped",
                                            "reported": False, "report_text": notice}}).matched_count:
        return
    _archive(tg, job, notice)
    _finish_queue(tg, uid)
    _next_task(tg, uid, start=True)



def handle_callback(cq, tg, is_admin, admin_ids):
    data = str(cq.get("data") or "")
    if not data.startswith("auto:"):
        return False
    uid = int((cq.get("from") or {}).get("id") or 0)
    chat = (cq.get("message") or {}).get("chat") or {}
    if str(chat.get("type") or "") != "private" or uid not in admin_ids or not is_admin(uid):
        return True
    job = _load_job(uid)
    if not job:
        return True
    data, _, job_id = data.rpartition(":")
    if job_id != job.get("job_id") or int(chat.get("id") or 0) != uid:
        return True
    if int((cq.get("message") or {}).get("message_id") or 0) != int(job.get("panel_message_id") or 0):
        if data.startswith(("auto:absent:", "auto:proof:", "auto:send:")) and uid not in _RUNNING:
            pending = _pending_copy(job)
            if pending:
                _copy_check(tg, job, pending, confirm=data.startswith("auto:absent:"))
        return True
    if uid in _RUNNING and data != "auto:cancel":
        return True
    if data == "auto:reconnect" and job["step"] == "mt_reconnect":
        from features import owner_settings
        try:
            if not owner_settings.mt_ready():
                raise ValueError()
            asyncio.run(owner_settings.verify_account())
        except Exception:
            _pause_connection(tg, job, job["mt_resume"])
            return True
        if _save_job(job, step=job["mt_resume"], last_error=""):
            _start_worker(tg, job)
        return True
    if _error_action(tg, job, data):
        return True
    if data.startswith(("auto:proof:", "auto:absent:", "auto:check:", "auto:send:")):
        _, action, token = data.split(":")
        check = job.get("copy_check")
        pending = _pending_copy(job)
        if not pending:
            return True
        if not check or check[:2] != [pending[0], token]:
            # A stale or pre-upgrade button may reopen the check, never authorize a send.
            _copy_check(tg, job, pending, confirm=action == "absent")
            return True
        if action == "send" and check[2]:
            _resolve_copy(tg, job, pending)
        elif action == "proof":
            _copy_check(tg, job, pending, "Forward the existing destination video or paste its Telegram post link.", accept=True)
        else:
            _copy_check(tg, job, pending, confirm=action == "absent")
        return True
    if data in {"auto:retry", "auto:skip"}:
        _scan_action(tg, job, data)
        return True
    if data == "auto:remove":
        token = secrets.token_hex(6)
        ids = [j["job_id"] for j in _active_jobs(uid)]
        if not _save_job(job, removal=[token, ids]):
            return True
        _panel(tg, job, f"AUTO · Remove all {len(ids)} saved tasks?\nPublished posts will stay unchanged.",
               [[_action("Confirm Remove All", "clear:" + token)], [_action("Back", "back")]])
        return True
    if data == "auto:back":
        _save_job(job, removal=None)
        _recovery_panel(tg, job)
        return True
    if data.startswith("auto:clear:"):
        saved = _active_jobs(uid)
        if job.get("removal") != [data.split(":")[-1], [j["job_id"] for j in saved]]:
            return True
        clear_saved(tg, uid)
        remaining = _current_job(uid)
        if remaining:
            _recovery_panel(tg, remaining)
        else:
            _STATES.pop(uid, None)
            _finish_panel(tg, job, "All saved /auto tasks removed.")
        return True
    if data == "auto:start" and job.get("step") == "queued":
        _begin_queue(tg, uid)
        return True
    if data == "auto:cancel":
        _cancel(tg, uid, job)
        return True
    if data == "auto:missing:add" and job.get("step") in {"missing", "missing_input"}:
        job["step"] = "missing_input"
        _save_job(job)
        missing, _ = _missing_qualities(job)
        slots = "\n".join(f"Episode {ep:02d}: {', '.join(qs)}" for ep, qs in missing[:30])
        _panel(tg, job, "AUTO · Send or forward a missing video, or paste a source link. "
               "Include episode and quality if multiple slots are missing.\n" + slots, [_scan_actions()])
        return True
    if data == "auto:resume":
        step = job["step"]
        if step in _INPUT_STEPS:
            if step == "configuration_failed" and not _save_job(job, step="details"):
                return True
            _panel(tg, job, "AUTO · CONTINUE\n" + _INPUT_STEPS[step])
        elif step in {"scanning", "change", "filebots_ready", "delivery"}:
            _start_worker(tg, job)
        else:
            _recovery_panel(tg, job)
        return True
    return True


def recover_pending(tg, is_admin, admin_ids):
    """Offer explicit recovery for temporary jobs after a process restart."""
    jobs, _ = _collections()
    if jobs is None:
        return
    for uid in sorted({int(value) for value in admin_ids if int(value) > 0}):
        if not is_admin(uid):
            continue
        try:
            for stale in jobs.find({"uid": uid, "status": "cleanup_pending"}):
                _cleanup_job(uid, stale["_id"])
            _finish_queue(tg, uid)
            job = _current_job(uid)
            if job and job.get("cancel_requested"):
                _cleanup_job(uid, job["_id"])
                job = _current_job(uid)
        except Exception as exc:
            print(f"AUTO STARTUP RECOVERY READ ERROR uid={uid}: {exc}", flush=True)
            continue
        # Startup recovery can overlap the first webhook after deployment.
        if not job or (job["step"] in _DRAFT_STEPS and job.get("draft_boot") == _DRAFT_BOOT):
            continue
        _STATES[int(uid)] = str(job.get("job_id") or job.get("_id"))
        try:
            if uid not in _RUNNING:
                _recovery_panel(tg, job, startup=True)
        except Exception as exc:
            print(f"AUTO RECOVERY PANEL ERROR uid={uid}: {type(exc).__name__}", flush=True)
