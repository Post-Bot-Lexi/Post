"""Persistent shared Clock-style alarms and anime reminders."""
import re
import uuid
from datetime import date, datetime, time as clock_time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

COLLECTION = "reminders"
DELIVERIES_COLLECTION = "runtime_alarm_deliveries"
BOT_WIDE_OWNER_ID = 0
ALARM_KINDS = {"anime", "general"}


def ensure_indexes(db):
    collection = db[COLLECTION]
    collection.create_index([("owner_id", 1), ("enabled", -1), ("next_fire_at", 1)], name="alarms_by_owner_due")
    collection.create_index([("alarm_id", 1)], unique=True, name="uniq_reminder_alarm_id")
    deliveries = db[DELIVERIES_COLLECTION]
    deliveries.create_index([("delivery_key", 1)], unique=True, name="uniq_alarm_delivery")
    deliveries.create_index([("created_at", 1)], expireAfterSeconds=2592000, name="alarm_delivery_ttl")


def _zone(name):
    try:
        return ZoneInfo(str(name or "Asia/Kolkata"))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError("Timezone is not valid.")


def next_fire_at(now, time_value, timezone_name, repeat="once", days=None, date_value=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    zone = _zone(timezone_name)
    try:
        hour, minute = [int(part) for part in str(time_value).split(":", 1)]
        alarm_time = clock_time(hour, minute)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid alarm time.")
    repeat = str(repeat or "once").lower()
    local_now = now.astimezone(zone)
    if repeat == "once":
        try:
            alarm_date = date.fromisoformat(str(date_value or local_now.date().isoformat()))
        except ValueError:
            raise ValueError("Choose a valid reminder date.")
        candidate = datetime.combine(alarm_date, alarm_time, tzinfo=zone)
        if candidate.astimezone(timezone.utc) <= now:
            raise ValueError("Choose a future date and time.")
        return candidate.astimezone(timezone.utc)
    if repeat == "daily":
        candidate = datetime.combine(local_now.date(), alarm_time, tzinfo=zone)
        if candidate.astimezone(timezone.utc) <= now:
            candidate += timedelta(days=1)
        return candidate.astimezone(timezone.utc)
    if repeat == "weekly":
        selected = sorted({int(day) for day in (days or []) if str(day).lstrip("-").isdigit() and 0 <= int(day) <= 6})
        if not selected:
            raise ValueError("Select at least one repeat day.")
        for offset in range(8):
            target_date = local_now.date() + timedelta(days=offset)
            if target_date.weekday() not in selected:
                continue
            candidate = datetime.combine(target_date, alarm_time, tzinfo=zone)
            if candidate.astimezone(timezone.utc) > now:
                return candidate.astimezone(timezone.utc)
        raise ValueError("Could not calculate the next alarm time.")
    raise ValueError("Repeat must be Once, Daily, or Weekly.")


def save_alarm(db, uid, payload, now=None):
    payload = payload if isinstance(payload, dict) else {}
    ensure_indexes(db)
    alarm_id = str(payload.get("alarm_id") or "").strip()[:64]
    existing = db[COLLECTION].find_one({"alarm_id": alarm_id, "owner_id": BOT_WIDE_OWNER_ID}) if alarm_id else None
    if alarm_id and not existing and not alarm_id.startswith("dub_"):
        raise ValueError("Reminder not found.")
    kind = str(payload.get("kind") or "general").strip().lower()
    if kind not in ALARM_KINDS:
        raise ValueError("Choose a valid reminder type.")

    title = str(payload.get("title") or payload.get("anime_title") or "").strip()[:80]
    anime_title = (title if kind == "anime" else str(payload.get("anime_title") or "").strip())[:120]
    if kind == "anime" and not anime_title:
        raise ValueError("Anime name is required.")
    if not title:
        raise ValueError("Reminder name is required.")

    raw_episode = payload.get("episode_number", payload.get("episode", ""))
    episode_number = None
    episode_text = str(raw_episode or "").strip()[:40]
    if episode_text:
        match = re.search(r"(\d+)", episode_text)
        if match:
            episode_number = max(1, min(99999, int(match.group(1))))
            episode_text = "Episode " + str(episode_number).zfill(2)

    platform = str(payload.get("platform") or "").strip()[:80]
    season_label = str(payload.get("season_label") or "").strip()[:80]
    note = str(payload.get("note") or "").strip()[:500]
    timezone_name = str(payload.get("timezone") or "Asia/Kolkata").strip()[:80]
    _zone(timezone_name)
    time_value = str(payload.get("time") or "").strip()
    repeat = str(payload.get("repeat") or "once").lower()
    days = sorted({int(x) for x in (payload.get("days") or []) if str(x).lstrip("-").isdigit() and 0 <= int(x) <= 6})
    date_value = str(payload.get("date") or "").strip()[:10]
    enabled = bool(payload.get("enabled", True))
    now = now or datetime.now(timezone.utc)
    due = next_fire_at(now, time_value, timezone_name, repeat, days, date_value) if enabled else None
    created = existing.get("created_at") if existing else now
    creator = int(existing.get("created_by") or uid) if existing else int(uid)
    chat_id = int(existing.get("notify_chat_id") or creator) if existing else int(uid)
    doc = {
        "alarm_id": alarm_id or "al_" + uuid.uuid4().hex[:18],
        "owner_id": BOT_WIDE_OWNER_ID, "created_by": creator, "notify_chat_id": chat_id,
        "title": title, "note": note, "kind": kind,
        "anime_title": anime_title, "season_label": season_label,
        "episode": episode_text, "episode_number": episode_number,
        "platform": platform,
        "time": time_value, "timezone": timezone_name, "repeat": repeat, "days": days,
        "date": date_value, "enabled": enabled,
        "next_fire_at": due, "created_at": created, "updated_at": now,
        "delayed": False,
    }
    db[COLLECTION].replace_one({"alarm_id": doc["alarm_id"], "owner_id": BOT_WIDE_OWNER_ID}, doc, upsert=True)
    return doc


def toggle_alarm(db, uid, alarm_id, enabled, now=None):
    ensure_indexes(db)
    item = db[COLLECTION].find_one({"alarm_id": str(alarm_id), "owner_id": BOT_WIDE_OWNER_ID})
    if not item:
        return None
    now = now or datetime.now(timezone.utc)
    due = next_fire_at(now, item.get("time"), item.get("timezone"), item.get("repeat"),
                       item.get("days"), item.get("date")) if enabled else None
    db[COLLECTION].update_one(
        {"alarm_id": str(alarm_id), "owner_id": BOT_WIDE_OWNER_ID},
        {"$set": {"enabled": bool(enabled), "next_fire_at": due, "updated_at": now, "delayed": False},
         "$unset": {"completed_at": ""}},
    )
    item.update({"enabled": bool(enabled), "next_fire_at": due, "updated_at": now, "delayed": False})
    item.pop("completed_at", None)
    return item


def delay_alarm(db, uid, alarm_id, delay_minutes, now=None):
    ensure_indexes(db)
    try:
        delay_minutes = int(delay_minutes)
    except (TypeError, ValueError):
        raise ValueError("Choose a valid delay.")
    if delay_minutes not in {1440, 2880, 10080}:
        raise ValueError("Choose 1 day, 2 days, or 1 week.")
    item = db[COLLECTION].find_one({"alarm_id": str(alarm_id), "owner_id": BOT_WIDE_OWNER_ID})
    if not item:
        return None
    if not item.get("enabled"):
        raise ValueError("Enable this reminder before delaying it.")
    now = now or datetime.now(timezone.utc)
    scheduled = item.get("next_fire_at")
    if isinstance(scheduled, datetime):
        if scheduled.tzinfo is None:
            scheduled = scheduled.replace(tzinfo=timezone.utc)
        scheduled = scheduled.astimezone(timezone.utc)
    base = scheduled if isinstance(scheduled, datetime) and scheduled > now else now
    due = base + timedelta(minutes=delay_minutes)
    changes = {"next_fire_at": due, "updated_at": now, "delayed": True}
    if str(item.get("repeat") or "once") == "once":
        local_due = due.astimezone(_zone(item.get("timezone")))
        changes["date"] = local_due.date().isoformat()
    db[COLLECTION].update_one(
        {"alarm_id": str(alarm_id), "owner_id": BOT_WIDE_OWNER_ID},
        {"$set": changes},
    )
    item.update(changes)
    return item


def delete_alarm(db, uid, alarm_id):
    result = db[COLLECTION].delete_one({"alarm_id": str(alarm_id), "owner_id": BOT_WIDE_OWNER_ID})
    return bool(result.deleted_count)


def advance_after_fire(item, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    if str(item.get("repeat") or "once") == "once":
        return {"enabled": False, "next_fire_at": None, "completed_at": now}
    due = next_fire_at(now + timedelta(seconds=1), item.get("time"), item.get("timezone"),
                       item.get("repeat"), item.get("days"), item.get("date"))
    result = {"enabled": True, "next_fire_at": due, "completed_at": None}
    episode_number = item.get("episode_number")
    if episode_number is None:
        match = re.search(r"(\d+)", str(item.get("episode") or ""))
        episode_number = int(match.group(1)) if match else None
    if episode_number is not None:
        episode_number = min(99999, max(1, int(episode_number)) + 1)
        result["episode_number"] = episode_number
        result["episode"] = "Episode " + str(episode_number).zfill(2)
    return result


def public_alarm(item):
    due = item.get("next_fire_at")
    return {
        "alarm_id": str(item.get("alarm_id") or ""), "title": str(item.get("title") or ""),
        "kind": str(item.get("kind") or "general"),
        "anime_title": str(item.get("anime_title") or ""),
        "season_label": str(item.get("season_label") or ""),
        "episode": str(item.get("episode") or ""), "episode_number": item.get("episode_number"),
        "platform": str(item.get("platform") or ""), "note": str(item.get("note") or ""),
        "time": str(item.get("time") or ""), "timezone": str(item.get("timezone") or "Asia/Kolkata"),
        "repeat": str(item.get("repeat") or "once"), "days": list(item.get("days") or []),
        "date": str(item.get("date") or ""),
        "delayed": bool(item.get("delayed")), "enabled": bool(item.get("enabled")),
        "next_fire_at": due.isoformat() if isinstance(due, datetime) else None,
        "created_by": int(item.get("created_by") or 0),
    }
