"""Owner-scoped, ordered copy tasks. An interrupted delivery is never replayed."""
import secrets
import threading

from features import change

_ITEMS = None
_PREFERENCES = None


def _preferences():
    global _PREFERENCES
    if _PREFERENCES is None:
        _PREFERENCES = _items().database["copy_last_destinations"]
    return _PREFERENCES


def last_destinations(uid):
    try:
        return (_preferences().find_one({"_id": uid}) or {}).get("destinations", [])
    except Exception:
        return []


def remember(uid, destinations):
    try:
        _preferences().update_one({"_id": uid}, {"$set": {"destinations": destinations}}, upsert=True)
    except Exception as exc:
        print(f"Copy destination history unavailable: {type(exc).__name__}", flush=True)



def _items():
    global _ITEMS
    if _ITEMS is None:
        header = change._queue_collection()
        if header is None:
            raise RuntimeError("Copy queue storage is unavailable.")
        _ITEMS = header.database["copy_task_queue_items"]
        _ITEMS.create_index([("uid", 1), ("sequence", 1)], unique=True)
    return _ITEMS


def tasks(uid):
    return list(_items().find({"uid": uid}).sort([("sequence", 1)]))


def clear(uid):
    _items().delete_many({"uid": uid})


def _edit(tg, uid, mid, text, rows=None):
    return tg("editMessageText", {"chat_id": uid, "message_id": mid, "text": text[:3900],
                                  "reply_markup": {"inline_keyboard": rows or []}})


def choices(token):
    return [[{"text": "Use Last Destination", "callback_data": "copyq:same:" + token},
             {"text": "Choose Another", "callback_data": "copyq:new:" + token}]]


def destination_label(destinations):
    return ", ".join(f"{str(d.get('title') or 'Chat')[:55]} ({d['id']})" for d in destinations)


def controls(tg, uid, state, saved):
    task = saved[-1]
    mid = state["progress_message_id"]
    state.update(step="queue_confirm", token=task["_id"], destinations=task["destinations"],
                 destination_ids=[d["id"] for d in task["destinations"]])
    if any(t["status"] != "queued" for t in saved):
        return _edit(tg, uid, mid, "Copy interrupted. Check the last delivery. Use /cancel to clear the queue without replaying posts.")
    token = task["_id"]
    message_label = "message" if task["count"] == 1 else "messages"
    dest_label = "destination" if len(task["destinations"]) == 1 else "destinations"
    return _edit(tg, uid, mid,
                 f"COPY MESSAGES · TASK {task['sequence']}\n✨ Saved {task['count']} {message_label} for "
                 f"{len(task['destinations'])} {dest_label}.\nLast: {destination_label(task['destinations'])}\n"
                 "Choose where to send the next task, or tap Start to deliver the saved queue.",
                 choices(token) + [[{"text": "Start", "callback_data": "copyq:start:" + token}]])


def save(tg, uid, state, last=None, done_id=None):
    mid = state.get("progress_message_id")
    if not mid:
        return tg("sendMessage", {"chat_id": uid, "text": "The task message is missing. Restart /copy_messages."})
    entries = state.get("source_message_ids") or []
    if last is None and not entries:
        return _edit(tg, uid, mid, "Send a message first.")
    try:
        saved = tasks(uid)
        if len(saved) >= 100 or any(t["status"] != "queued" for t in saved):
            return controls(tg, uid, state, saved)
        first = int(state.get("source_first_id") or 0)
        task = {"uid": uid, "_id": state.setdefault("task_id", secrets.token_hex(12)),
                "status": "queued", "sequence": (saved[-1]["sequence"] + 1 if saved else 1),
                "destinations": state["destinations"], "mid": mid, "done_id": done_id,
                "source": uid if entries else state["source_chat_id"],
                "first": entries or first, "last": last,
                "source_title": state.get("source_title") or "Direct messages",
                "count": len(entries) if entries else last - first + 1}
        if task["_id"] not in [t["_id"] for t in saved]:
            _items().update_one({"_id": task["_id"], "uid": uid}, {"$setOnInsert": task}, upsert=True)
            saved.append(task)
        return controls(tg, uid, state, saved)
    except Exception:
        return _edit(tg, uid, mid, "Could not confirm queue storage. Open /copy_messages to check before retrying.")


def restore(tg, uid, state):
    try:
        saved = tasks(uid)
    except Exception:
        tg("sendMessage", {"chat_id": uid, "text": "Copy queue storage unavailable. Retry /copy_messages."})
        return True
    if not saved:
        return False
    # A slash command starts a new view even if old messages are still editable.
    for task in saved:
        result = tg("sendMessage", {"chat_id": uid, "text":
                    f"Copy task {task['sequence']} · {task['count']} message(s) · {task['status']}"})
        if not result.get("ok"):
            return True
        task["mid"] = result["result"]["message_id"]
        _items().update_one({"_id": task["_id"], "uid": uid}, {"$set": {"mid": task["mid"]}})
    state["progress_message_id"] = saved[-1]["mid"]
    if controls(tg, uid, state, saved).get("ok"):
        for task in saved:
            if task.get("done_id"):
                tg("deleteMessage", {"chat_id": uid, "message_id": task["done_id"]})
    return True


def next_task(tg, uid, state, picker):
    previous = state["progress_message_id"]
    destinations = [] if picker else state["destinations"]
    tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": previous, "reply_markup": {"inline_keyboard": []}})
    state.clear()
    state.update(queue_mode=True, step="destination" if picker else "source", bot_messages=[],
                 destinations=destinations, destination_ids=[d["id"] for d in destinations])


def start(tg, uid, state, send_range):
    if state.get("step") != "queue_confirm":
        return
    try:
        saved = tasks(uid)
    except Exception:
        return _edit(tg, uid, state["progress_message_id"], "Storage unavailable. Reopen /copy_messages.")
    if (not saved or saved[-1]["_id"] != state.get("token")
            or any(t["status"] != "queued" for t in saved)):
        return
    event = threading.Event()
    state.update(step="copying", cancel_event=event)
    worker = threading.Thread(target=_run, args=(tg, uid, state, saved, event, send_range),
                              daemon=True, name=f"copy-queue-{uid}")
    state["worker"] = worker
    worker.start()


def _run(tg, uid, state, saved, event, send_range):
    try:
        for task in saved:
            if event.is_set():
                return
            key = {"uid": uid, "_id": task["_id"]}
            if not _items().update_one(dict(key, status="queued"), {"$set": {"status": "running"}}).matched_count:
                return
            mid = task["mid"]
            title = f"COPY MESSAGES · TASK {task['sequence']}"
            if not _edit(tg, uid, mid, f"{title}\nCopying {task['count']} message(s)…").get("ok"):
                _items().update_one(key, {"$set": {"status": "queued"}})
                return
            report = []
            failed = False
            unavailable = 0
            direct = isinstance(task["first"], list)
            for target in task["destinations"]:
                if event.is_set():
                    return
                count, records = send_range(tg, task["source"], task["first"], task["last"],
                                            target["id"], event, probe_chat_id=None if direct else uid)
                if event.is_set():
                    return
                skipped = sum(bool(r.get("skipped")) for r in records)
                unavailable += skipped
                errors = [r for r in records if not r.get("ok") and not r.get("skipped")]
                label = str(target.get("title") or target["id"])[:75]
                report.append(f"{label} · {count} copied, {skipped} unavailable, {len(errors)} failed")
                if errors or count + skipped != task["count"]:
                    failed = True
                    report.append(str(errors[0].get("error", ""))[:160] if errors else "Incomplete delivery")
                    break
            status = "Paused. Check delivery before /cancel." if failed else "✨ Complete"
            final = task is saved[-1] and not failed
            rows = choices(task["_id"]) if final else None
            if final:
                report.extend(["", "Next task? Last: " + destination_label(task["destinations"])])
            if not _edit(tg, uid, mid, "\n".join([title, status, *report]), rows).get("ok") or failed:
                _items().update_one(key, {"$set": {"status": "review"}})
                return
            _items().delete_one(key)
            remember(uid, task["destinations"])
            if direct and not unavailable:
                for entry in task["first"]:
                    tg("deleteMessage", {"chat_id": uid, "message_id": entry["message_id"]})
        state.update(step="finished", token=task["_id"], progress_message_id=task["mid"],
                     destinations=task["destinations"], destination_ids=[d["id"] for d in task["destinations"]])
    except Exception as exc:
        print(f"Copy queue stopped uid={uid} error={type(exc).__name__}", flush=True)
        if not event.is_set():
            _edit(tg, uid, task["mid"], "Copy interrupted. Check deliveries before /cancel.")
    finally:
        if state.get("step") == "copying":
            state["step"] = "review"
