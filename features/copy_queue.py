"""Owner-scoped, ordered copy tasks. An interrupted delivery is never replayed."""
import secrets
import threading

from core import telegram_limits
from features import change

_ITEMS = None
_PREFERENCES = None
RESUMABLE = {"waiting", "ready", "reporting"}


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
    response = telegram_limits.call(tg, "editMessageText", {
        "chat_id": uid, "message_id": mid, "text": text[:3900],
        "reply_markup": {"inline_keyboard": rows or []},
    })
    if not response.get("ok") and "message is not modified" in str(response.get("description", "")).lower():
        return {"ok": True, "result": {"message_id": mid}}
    return response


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


def next_task(tg, uid, state, picker):
    previous = state["progress_message_id"]
    destinations = [] if picker else state["destinations"]
    tg("editMessageReplyMarkup", {"chat_id": uid, "message_id": previous, "reply_markup": {"inline_keyboard": []}})
    state.clear()
    state.update(queue_mode=True, step="destination" if picker else "source", bot_messages=[],
                 destinations=destinations, destination_ids=[d["id"] for d in destinations])


def start(tg, uid, state, send_range, *, recovering=False):
    if state.get("step") != "queue_confirm":
        return
    try:
        saved = tasks(uid)
    except Exception:
        return _edit(tg, uid, state["progress_message_id"], "Storage unavailable. Reopen /copy_messages.")
    if (not saved or saved[-1]["_id"] != state.get("token")
            or saved[0]["status"] not in (RESUMABLE if recovering else {"queued"})
            or any(t["status"] != "queued" for t in saved[1:])):
        return
    event = threading.Event()
    state.update(step="copying", cancel_event=event)
    worker = threading.Thread(target=_run, args=(tg, uid, state, saved, event, send_range),
                              daemon=True, name=f"copy-queue-{uid}")
    state["worker"] = worker
    worker.start()


def _checkpoint(key, cursor):
    """Persist only on a confirmed rejection. A running mutation needs manual review."""
    def transition(deadline):
        waiting = deadline is not None
        before, after = ("running", "waiting") if waiting else ("waiting", "running")
        values = {"status": after, "retry_at": deadline, "cursor": cursor}
        if not _items().update_one(dict(key, status=before), {"$set": values}).matched_count:
            raise telegram_limits.OperationCancelled()
    return transition


def _transition(key, before, after, **fields):
    if not _items().update_one(dict(key, status=before), {"$set": dict(fields, status=after)}).matched_count:
        raise telegram_limits.OperationCancelled()


def _transport(tg, key, cursor, event):
    """Only an in-flight copy is unsafe to replay. Persist each confirmed offset."""
    def request(method, payload):
        if method != "copyMessage":
            return tg(method, payload)
        with telegram_limits.cancellable(event):
            telegram_limits.gate.wait("bot")
            _transition(key, "ready", "running", cursor=cursor)
            with telegram_limits.operation(checkpoint=_checkpoint(key, cursor)):
                response = telegram_limits.call(tg, method, payload, cancel_event=event)
            if response.get("ok") and (response.get("result") or {}).get("message_id"):
                confirmed = dict(cursor, offset=cursor["offset"] + 1, copied=cursor["copied"] + 1)
                confirmed.pop("prepared", None)
                _transition(key, "running", "ready", cursor=confirmed)
            else:
                from features.forward import _is_missing_source_error
                if _is_missing_source_error(response.get("description")):
                    skipped = dict(cursor, offset=cursor["offset"] + 1)
                    skipped.pop("prepared", None)
                    _transition(key, "running", "ready", cursor=skipped)
            return response
    return request


def _run(tg, uid, state, saved, event, send_range):
    try:
        for task in saved:
            if event.is_set():
                return
            key = {"uid": uid, "_id": task["_id"]}
            recovering = task["status"] in RESUMABLE
            if recovering:
                with telegram_limits.cancellable(event):
                    telegram_limits.gate.wait("bot", until=task.get("retry_at"))
            # A stale startup snapshot cannot reclaim a task after another worker advances it.
            owner = secrets.token_hex(12)
            status = "reporting" if task["status"] == "reporting" else "ready"
            _transition(dict(key, worker=task.get("worker")), task["status"], status,
                        worker=owner, retry_at=None)
            key["worker"] = owner
            mid = task["mid"]
            title = f"COPY MESSAGES · TASK {task['sequence']}"
            if not recovering:
                with telegram_limits.cancellable(event):
                    result = _edit(tg, uid, mid, f"{title}\nCopying {task['count']} message(s)…")
                if not result.get("ok"):
                    _transition(key, "ready", "queued")
                    return
            cursor = task.get("cursor") or {}
            report = list(cursor.get("report", []))
            failed = False
            unavailable = cursor.get("unavailable", 0)
            direct = isinstance(task["first"], list)
            for index, target in enumerate(task["destinations"]):
                if status == "reporting":
                    break
                if index < cursor.get("destination", 0):
                    continue
                if event.is_set():
                    return
                offset = cursor.get("offset", 0)
                base = cursor.get("copied", 0)
                cursor.update(destination=index, base=base, report=report, unavailable=unavailable)
                with telegram_limits.cancellable(event):
                    count, records = send_range(
                        _transport(tg, key, cursor, event), task["source"], task["first"], task["last"],
                        target["id"], event, probe_chat_id=None if direct else uid, cursor=cursor,
                    )
                if event.is_set():
                    return
                count += base
                skipped = offset - base + sum(bool(r.get("skipped")) for r in records)
                unavailable += skipped
                cursor = {}
                errors = [r for r in records if not r.get("ok") and not r.get("skipped")]
                label = str(target.get("title") or target["id"])[:75]
                report.append(f"{label} · {count} copied, {skipped} unavailable, {len(errors)} failed")
                if errors or count + skipped != task["count"]:
                    failed = True
                    report.append(str(errors[0].get("error", ""))[:160] if errors else "Incomplete delivery")
                    break
            if status == "reporting":
                report, unavailable = list(task["report"]), task["unavailable"]
            elif not failed:
                _transition(key, "ready", "reporting", report=report, unavailable=unavailable)
            status = "Paused. Check delivery before /cancel." if failed else "✨ Complete"
            final = task is saved[-1] and not failed
            rows = choices(task["_id"]) if final else None
            if final:
                report.extend(["", "Next task? Last: " + destination_label(task["destinations"])])
            if failed:
                _items().update_one(key, {"$set": {"status": "review"}})
            with telegram_limits.cancellable(event):
                edited = _edit(tg, uid, mid, "\n".join([title, status, *report]), rows)
            if failed or not edited.get("ok"):
                return
            _items().delete_one(key)
            if direct and not unavailable:
                for entry in task["first"]:
                    tg("deleteMessage", {"chat_id": uid, "message_id": entry["message_id"]})
        state.update(step="finished", token=task["_id"], progress_message_id=task["mid"],
                     destinations=task["destinations"], destination_ids=[d["id"] for d in task["destinations"]])
    except telegram_limits.OperationCancelled:
        return
    except Exception as exc:
        print(f"Copy queue stopped uid={uid} error={type(exc).__name__}", flush=True)
        if not event.is_set():
            _edit(tg, uid, task["mid"], "Copy interrupted. Check deliveries before /cancel.")
    finally:
        if state.get("step") == "copying":
            state["step"] = "review"
