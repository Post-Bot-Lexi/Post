"""Owner-only batch replacement. Only a confirmed channel forward can be edited."""
import copy
import secrets
import threading
from dataclasses import dataclass, field

ALLOWED = {"photo", "video", "audio", "animation", "document", "live_photo"}
VISUAL = {"photo", "video", "live_photo"}
_STATES = {}


def replacement(msg, extract):
    if msg.get("live_photo"):
        live = msg["live_photo"]
        photo = extract({"photo": live.get("photo") or msg.get("photo")})
        if photo and live.get("file_id"):
            return {"type": "live_photo", "media": live["file_id"], "photo": photo["file_id"]}
        return None
    item = extract(msg)
    if item and item["type"] in ALLOWED and item.get("file_id"):
        return {"type": item["type"], "media": item["file_id"]}


def target(msg, media):
    origin = msg.get("forward_origin") or {}
    if origin and origin.get("type") != "channel":
        raise ValueError("Forward a post directly from its channel, with the channel tag visible.")
    chat = origin.get("chat") if origin else msg.get("forward_from_chat")
    chat = chat or {}
    cid = int(chat.get("id") or 0)
    mid = int((origin.get("message_id") if origin else msg.get("forward_from_message_id")) or 0)
    if cid >= 0 or mid <= 0 or chat.get("type") != "channel":
        raise ValueError("A direct channel forward is required. Copies and links are not accepted.")
    if msg.get("rich_message") or not (msg.get("text") or any(msg.get(k) for k in ALLOWED)):
        raise ValueError("This post cannot be converted without losing its content.")
    if msg.get("media_group_id"):
        ok = (media["type"] in VISUAL if any(msg.get(k) for k in VISUAL)
              else media["type"] in {"audio", "document"} and msg.get(media["type"]))
        if not ok:
            raise ValueError("The replacement type is incompatible with this album.")
    caption = msg.get("text") or msg.get("caption") or ""
    if len(caption) > 1024:
        raise ValueError("This post exceeds the 1,024 character caption limit. It was not queued.")
    data = dict(media, caption=caption)
    if media["type"] == "photo":
        if msg.get("video") is not None:
            video_id = (msg.get("video") or {}).get("file_id")
            if not video_id:
                raise ValueError("Cannot change the cover without the original video ID.")
            data.update(type="video", media=video_id, cover=media["media"])
        elif not (msg.get("photo") or msg.get("text")) or msg.get("live_photo"):
            raise ValueError("Forward a Telegram video, photo or text post for this image batch.")
    entities = msg.get("entities" if msg.get("text") else "caption_entities")
    if entities:
        data["caption_entities"] = copy.deepcopy(entities)
    if media["type"] in VISUAL | {"animation"}:
        if msg.get("show_caption_above_media"):
            data["show_caption_above_media"] = True
        if msg.get("has_media_spoiler"):
            data["has_spoiler"] = True
    return (cid, mid), {"chat_id": cid, "message_id": mid, "media": data,
                        "reply_markup": copy.deepcopy(msg.get("reply_markup"))}


@dataclass
class Batch:
    media: dict = field(default_factory=dict)
    posts: dict = field(default_factory=dict)
    revision: str = ""
    panel: int = 0
    timer: object = None
    busy: bool = False


def clear(uid):
    state = _STATES.pop(uid, None)
    if state and state.timer:
        state.timer.cancel()


def start(ui, uid, mid=None):
    clear(uid)
    state = Batch()
    _STATES[uid] = state
    title = "REPLACE MEDIA\n\nSend one photo to replace photos and change video covers in the same batch.\n\nFor other replacements, send a video, live photo, animation, audio file or document."
    rows = [[ui.btn("Back", "root")]] if mid and ui.PAGE_PARENTS.get(uid) else None
    if mid and not rows:
        result = ui.tg("editMessageText", {"chat_id": uid, "message_id": mid,
                     "text": title, "reply_markup": {"inline_keyboard": []}})
    else:
        result = (ui.edit(uid, mid, title, rows, uid=uid) if mid
                  else ui.command_panel_send(uid, uid, title, rows))
    if not result.get("ok"):
        clear(uid)


def _collect(ui, uid, state):
    active = ui._active_panel_for_chat(uid)
    if active:
        note = ("Forward videos to change their covers, photos to replace them, or text posts to add the photo."
                if state.media.get("type") == "photo" else "Forward the original posts.")
        return ui.edit(uid, active[1], f"REPLACE MEDIA\n\n{note} Forward directly from channels with the channel tag visible.",
                [[ui.btn("Back", "rm:back"), ui.btn("Cancel", "rm:cancel", style="danger")]], uid=uid)


def _schedule(ui, uid, state):
    if state.timer:
        state.timer.cancel()
    revision = secrets.token_hex(8)
    state.revision = revision
    state.panel = 0
    generation = ui._process_generation(uid)

    def ready():
        with ui._update_user_lock(uid):
            if (_STATES.get(uid) is not state or state.revision != revision or
                    generation != ui._process_generation(uid) or state.busy):
                return
            state.timer = None
            channels = len({cid for cid, _ in state.posts})
            rows = [[ui.btn("Replace", "rm:apply:" + revision, style="success")],
                    [ui.btn("Back", "rm:back"), ui.btn("Cancel", "rm:cancel", style="danger")]]
            count = len(state.posts)
            posts = "post" if count == 1 else "posts"
            chats = "channel" if channels == 1 else "channels"
            info = "Replacement type: " + state.media["type"].replace("_", " ")
            if state.media["type"] == "photo":
                covers = sum("cover" in p["media"] for p in state.posts.values())
                info = f"Video covers: {covers} · Photos: {count - covers}"
            active = ui._active_panel_for_chat(uid)
            if not active or active[0] != uid:
                return
            result = ui.edit(
                uid, active[1], f"REPLACE MEDIA\n\n{count} unique {posts} in {channels} {chats}.\n"
                f"{info}\n"
                "Forward more posts or tap Replace to edit the originals.", rows, uid=uid)
            if result.get("ok"):
                state.panel = active[1]
            else:
                ui.send(uid, "Confirmation failed. Forward the last post again to retry.")

    state.timer = threading.Timer(1.0, ready)
    state.timer.daemon = True
    state.timer.start()


def receive(ui, uid, msg):
    state = _STATES.get(uid)
    if not state:
        return False
    mid = int(msg.get("message_id") or 0)
    if not state.media:
        media = replacement(msg, ui.extract_media)
        if not media or msg.get("media_group_id"):
            ui._track_transient(uid, mid)
            ui.send(uid, "Send a single supported media file, outside an album.")
            return True
        state.media = media
        result = _collect(ui, uid, state)
        # The accepted file_id is sufficient. Retire only the owner's private
        # upload after Telegram has actually displayed the next instruction.
        if result and result.get("ok") and mid:
            ui._delete_private_transient_ids(uid, [mid])
        else:
            state.media = {}
            ui._track_transient(uid, mid)
        return True
    ui._track_transient(uid, mid)
    try:
        key, payload = target(msg, state.media)
    except ValueError as error:
        ui.send(uid, str(error))
        return True
    state.posts[key] = payload
    _schedule(ui, uid, state)
    return True


def _apply(ui, uid, state):
    permissions = {}
    failures = []
    total = len(state.posts)
    for (cid, mid), post in list(state.posts.items()):
        try:
            if cid not in permissions:
                permissions[cid] = ui._edit_source_permission(cid)
            allowed, reason = permissions[cid]
            if not allowed:
                raise ValueError(reason)
            payload = dict(post)
            markup = payload.pop("reply_markup") or ui._lookup_source_keyboard(cid, mid)
            if markup:
                payload["reply_markup"] = markup
            result = ui.tg("editMessageMedia", payload)
            error = str(result.get("description") or "")
            if not result.get("ok") and "message is not modified" not in error.lower().replace("_", " "):
                raise ValueError(error or "Telegram could not verify the edit.")
            state.posts.pop((cid, mid))
        except Exception as exc:
            reason = str(exc)[:160] if isinstance(exc, ValueError) else "Could not verify this edit."
            failures.append(f"{cid}/{mid} — {reason}")
    edited = total - len(failures)
    summary = "Updated 1 post." if total == 1 else f"Updated {edited} of {total} posts."
    if failures:
        _collect(ui, uid, state)
        ui.send(uid, f"{edited} updated, {len(failures)} failed. Forward a failed post again to retry the remaining batch.")
        for offset in range(0, len(failures), 15):
            ui.send(uid, "\n".join(failures[offset:offset + 15]))
    else:
        clear(uid)
        ui.edit(uid, state.panel, "REPLACE MEDIA\n\nChoose another batch or return to the menu.",
                [[ui.btn("New Batch", "rm:new"), ui.btn("Back", "root")]], uid=uid)
        ui.send(uid, "✨ " + summary)


def callback(ui, uid, mid, data):
    active = ui._active_panel_for_chat(uid)
    if not active or active != (uid, mid):
        return
    state = _STATES.get(uid)
    if data in {"rm:cancel", "rm:new", "rm:back"}:
        if state and state.busy:
            return
        if data == "rm:back" and state and state.posts:
            state.posts.clear()
            state.revision = ""
            state.panel = 0
            if state.timer:
                state.timer.cancel()
            _collect(ui, uid, state)
            return
        clear(uid)
        if data == "rm:cancel":
            ui.admin_root(uid, mid, True)
            ui.send(uid, "Replacement cancelled.")
        else:
            start(ui, uid, mid)
        return
    if (not state or state.busy or state.timer or not state.posts or not state.revision
            or mid != state.panel or data != "rm:apply:" + state.revision):
        return
    state.busy = True
    state.revision = ""
    try:
        _apply(ui, uid, state)
    finally:
        state.busy = False
