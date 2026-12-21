"""Automatic Anime pipeline primitives.

This module deliberately keeps transient workflow state in process memory only.
The scanner/runner functions are pure and can be tested without Telegram or MongoDB.
"""
from __future__ import annotations

import re
import threading
import unicodedata

_LOCK = threading.RLock()
_STATES: dict[int, dict] = {}

# Unicode mathematical alphabets and Telegram entity styling are presentation,
# not semantic differences. NFKC handles the mathematical alphabets; this table
# covers small-cap glyphs that NFKC intentionally leaves unchanged.
_SMALL_CAPS = str.maketrans({
    "ᴀ":"a","ʙ":"b","ᴄ":"c","ᴅ":"d","ᴇ":"e","ғ":"f","ɢ":"g","ʜ":"h",
    "ɪ":"i","ᴊ":"j","ᴋ":"k","ʟ":"l","ᴍ":"m","ɴ":"n","ᴏ":"o","ᴘ":"p",
    "ǫ":"q","ʀ":"r","s":"s","ᴛ":"t","ᴜ":"u","ᴠ":"v","ᴡ":"w","x":"x",
    "ʏ":"y","ᴢ":"z",
})


def normalize_text(value: object) -> str:
    """Normalize font variants while retaining punctuation and word boundaries."""
    text = unicodedata.normalize("NFKC", str(value or "")).translate(_SMALL_CAPS)
    return re.sub(r"\s+", " ", text).strip()


def parse_episode_metadata(message: dict) -> dict:
    """Extract anime, season, episode and quality from a Telegram message."""
    raw = str((message or {}).get("caption") or (message or {}).get("text") or "")
    normalized = normalize_text(raw)
    season_match = re.search(r"\bseason\s*[:#-]?\s*(\d+)\b", normalized, re.I)
    episode_match = re.search(r"\bepisode\s*[:#-]?\s*(\d+)\b", normalized, re.I)
    quality_match = re.search(r"\b(480|720|1080|2160)\s*p\b", normalized, re.I)
    # The anime title is the first non-empty line, with a leading decorative
    # bullet removed. Do not infer a title from Season/Episode-only captions.
    title = next((line.strip(" \t‣▶➤-") for line in raw.splitlines() if line.strip()), "")
    title_norm = normalize_text(title)
    if re.match(r"^(season|episode|quality)\b", title_norm, re.I):
        title_norm = ""
    return {
        "anime": title_norm or None,
        "season": int(season_match.group(1)) if season_match else None,
        "episode": int(episode_match.group(1)) if episode_match else None,
        "quality": int(quality_match.group(1)) if quality_match else None,
        "raw": raw,
    }


def validate_range(first: dict, last: dict) -> dict:
    """Validate endpoint metadata; missing season is allowed, disagreement is not."""
    a, b = parse_episode_metadata(first), parse_episode_metadata(last)
    if a["episode"] is None or b["episode"] is None:
        raise ValueError("First aur Last dono messages mein Episode number detect hona chahiye.")
    if b["episode"] < a["episode"]:
        raise ValueError("Last Episode, First Episode se chhota nahi ho sakta.")
    if a["season"] is not None and b["season"] is not None and a["season"] != b["season"]:
        raise ValueError("First aur Last messages ke Season numbers match nahi karte.")
    if a["anime"] and b["anime"] and a["anime"].casefold() != b["anime"].casefold():
        raise ValueError("First aur Last messages ke Anime names match nahi karte.")
    return {
        "first_episode": a["episode"],
        "last_episode": b["episode"],
        "season": a["season"] if a["season"] is not None else b["season"],
        "anime": a["anime"] or b["anime"],
        "episode_count": b["episode"] - a["episode"] + 1,
    }


def scan_episode_messages(messages: list[dict], first_episode: int, last_episode: int) -> dict:
    """Build strict episode/quality buckets from already-fetched source messages."""
    expected = set(range(int(first_episode), int(last_episode) + 1))
    buckets = {episode: {} for episode in sorted(expected)}
    unexpected, ambiguous = [], []
    for message in messages:
        meta = parse_episode_metadata(message)
        episode, quality = meta["episode"], meta["quality"]
        if episode not in expected:
            unexpected.append(int((message or {}).get("message_id") or 0))
            continue
        if quality not in (480, 720, 1080):
            ambiguous.append(int((message or {}).get("message_id") or 0))
            continue
        if quality in buckets[episode]:
            raise ValueError(f"Episode {episode}: duplicate {quality}p source detected.")
        buckets[episode][quality] = int((message or {}).get("message_id") or 0)
    missing = {
        episode: [quality for quality in (480, 720, 1080) if quality not in qualities]
        for episode, qualities in buckets.items()
        if any(quality not in qualities for quality in (480, 720, 1080))
    }
    return {"episodes": buckets, "missing": missing, "unexpected": unexpected, "ambiguous": ambiguous}


def start(uid: int) -> None:
    with _LOCK:
        _STATES[int(uid)] = {"step": "first", "first": None, "last": None, "details": None}


def cancel(uid: int) -> bool:
    with _LOCK:
        return _STATES.pop(int(uid), None) is not None


def handle_message(msg: dict, tg, is_admin, admin_ids) -> bool:
    """Collect the three user-supplied references; never persist them."""
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    if not uid or cid != uid or uid not in admin_ids or not is_admin(uid):
        return False
    text = str(msg.get("text") or "").strip()
    if text.lower() in {"/cancel", "/stop"}:
        if cancel(uid):
            tg("sendMessage", {"chat_id": cid, "text": "Auto process cancelled. Temporary state cleared."})
            return True
    if text.split(maxsplit=1)[0].split("@", 1)[0].lower() == "/auto":
        start(uid)
        tg("sendMessage", {"chat_id": cid, "text": "Step 1/3: First Episode ka original message forward karo."})
        return True
    with _LOCK:
        state = _STATES.get(uid)
        if not state:
            return False
        step = state["step"]
        if step == "first":
            if not (msg.get("video") or msg.get("document") or msg.get("text") or msg.get("caption")):
                tg("sendMessage", {"chat_id": cid, "text": "Valid First Episode message bhejo."})
                return True
            state["first"] = msg
            state["step"] = "last"
            tg("sendMessage", {"chat_id": cid, "text": "Step 2/3: Last Episode ka original message forward karo."})
            return True
        if step == "last":
            try:
                summary = validate_range(state["first"], msg)
            except ValueError as exc:
                tg("sendMessage", {"chat_id": cid, "text": str(exc) + " Last Episode dobara bhejo."})
                return True
            state["last"] = msg
            state["range"] = summary
            state["step"] = "details"
            tg("sendMessage", {"chat_id": cid, "text": "Step 3/3: Original Season Details post (cover ke saath) forward karo."})
            return True
        if step == "details":
            if not (msg.get("photo") or msg.get("video") or msg.get("document") or msg.get("text") or msg.get("caption")):
                tg("sendMessage", {"chat_id": cid, "text": "Original Season Details message dobara bhejo."})
                return True
            state["details"] = msg
            state["step"] = "preflight_required"
            tg("sendMessage", {
                "chat_id": cid,
                "text": (
                    "Teen inputs receive ho gaye. Range: {first}–{last} ({count} episodes). "
                    "Abhi source-channel history scanner aur existing Change/Anime runners ka safe "
                    "handoff wire hona baaki hai; isliye koi media process/post start nahi kiya gaya. "
                    "Temporary references memory mein hain; /cancel se clear ho jayenge."
                ).format(first=state["range"]["first_episode"], last=state["range"]["last_episode"],
                         count=state["range"]["episode_count"])
            })
            return True
    return False
