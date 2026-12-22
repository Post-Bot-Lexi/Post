"""Copy selected source messages without changing their content.

Both selection modes deliver via Telegram copyMessage: one-by-one copies the
exact forwarded source message, while range copies the original source IDs.
This module never parses or substitutes post text/count variables.
Messages whose source IDs are hidden by Telegram cannot define a range.
"""
from core import telegram_limits
from features import copy_queue
import html
import copy
import re
import secrets
from features import destination_picker as _destination_picker
import threading
import time
from concurrent.futures import ThreadPoolExecutor

_LOCK = threading.RLock()
_STATES = {}
_RESULT_MESSAGES = {}
_SOURCE_MARKUP_CACHE = {}
_SOURCE_MARKUP_CACHE_LIMIT = 20000
# Probe cleanup must not add another serial network round-trip to every post.
_PROBE_DELETE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="forward-probe-cleanup")
_FILED_CHAT_TYPES = ("private",)

def cache_source_message(msg):
    """Cache keyboards observed directly or attached to forwarded channel posts."""
    chat = msg.get("chat") or {}
    source_chat = chat
    source_message_id = msg.get("message_id")
    if str(chat.get("type") or "") != "channel":
        origin = msg.get("forward_origin") or {}
        if isinstance(origin, dict) and origin.get("type") == "channel":
            source_chat = origin.get("chat") or {}
            source_message_id = origin.get("message_id")
        else:
            source_chat = msg.get("forward_from_chat") or {}
            source_message_id = msg.get("forward_from_message_id")
    if str(source_chat.get("type") or "channel") != "channel":
        return
    try:
        chat_id = int(source_chat.get("id"))
        message_id = int(source_message_id)
    except (TypeError, ValueError):
        return
    markup = msg.get("reply_markup")
    keyboard = markup.get("inline_keyboard") if isinstance(markup, dict) else None
    if not keyboard:
        return
    with _LOCK:
        _SOURCE_MARKUP_CACHE[(chat_id, message_id)] = {"inline_keyboard": keyboard}
        while len(_SOURCE_MARKUP_CACHE) > _SOURCE_MARKUP_CACHE_LIMIT:
            _SOURCE_MARKUP_CACHE.pop(next(iter(_SOURCE_MARKUP_CACHE)))

def has_active_state(uid):
    """Return whether this admin has an active /copy_messages conversation."""
    with _LOCK:
        return int(uid) in _STATES


_SOURCE_MARKUP_LOOKUP = None
_SOURCE_MARKUP_RANGE_LOOKUP = None


def set_source_markup_lookup(callback):
    global _SOURCE_MARKUP_LOOKUP
    _SOURCE_MARKUP_LOOKUP = callback if callable(callback) else None


def set_source_markup_range_lookup(callback):
    """Register an optional bulk lookup to avoid one database round-trip per post."""
    global _SOURCE_MARKUP_RANGE_LOOKUP
    _SOURCE_MARKUP_RANGE_LOOKUP = callback if callable(callback) else None


def _preserve_inline_button_labels(markup):
    """Mark imported source keyboard labels to bypass bot UI Small Caps styling."""
    if not isinstance(markup, dict):
        return markup
    markup = copy.deepcopy(markup)
    keyboard = markup.get("inline_keyboard")
    if isinstance(keyboard, list):
        for row in keyboard:
            for button in row or []:
                if isinstance(button, dict) and button.get("text") is not None:
                    button["_preserve_button_content"] = True
    return markup


def _cached_source_markup(chat_id, message_id):
    with _LOCK:
        markup = _SOURCE_MARKUP_CACHE.get((int(chat_id), int(message_id)))
    if isinstance(markup, dict):
        return markup.copy()
    lookup = _SOURCE_MARKUP_LOOKUP
    if callable(lookup):
        try:
            markup = lookup(int(chat_id), int(message_id))
            if isinstance(markup, dict) and markup.get("inline_keyboard"):
                with _LOCK:
                    _SOURCE_MARKUP_CACHE[(int(chat_id), int(message_id))] = markup
                return markup
        except Exception as exc:
            print(f"SOURCE KEYBOARD LOOKUP ERROR chat={chat_id} message={message_id}: {exc}", flush=True)
    return None


_BOT_ID_CACHE = 0
_BOT_ID_CACHE_LOCK = threading.Lock()


def _bot_admin_check(tg, chat_id, require_post=False):
    """Require bot admin rights, caching getMe to reduce picker latency."""
    global _BOT_ID_CACHE
    bot_id = int(_BOT_ID_CACHE or 0)
    if not bot_id:
        with _BOT_ID_CACHE_LOCK:
            bot_id = int(_BOT_ID_CACHE or 0)
            if not bot_id:
                me = tg("getMe", {})
                bot_id = int(((me.get("result") or {}).get("id") or 0))
                if me.get("ok") and bot_id:
                    _BOT_ID_CACHE = bot_id
    if not bot_id:
        return False, "Could not verify the bot account with Telegram."
    member = tg("getChatMember", {"chat_id": int(chat_id), "user_id": bot_id})
    if not member.get("ok"):
        return False, str(member.get("description") or "Bot cannot access this chat.")
    status = str((member.get("result") or {}).get("status") or "")
    if status not in {"administrator", "creator"}:
        return False, "Bot must be an administrator in both source and destination chats."
    if require_post and status != "creator" and (member.get("result") or {}).get("can_post_messages") is False:
        return False, "Bot needs the Post Messages permission in the destination channel."
    return True, ""


def _delete(tg, chat_id, message_id):
    try:
        if chat_id and message_id:
            tg("deleteMessage", {"chat_id": int(chat_id), "message_id": int(message_id)})
    except Exception as exc:
        print(f"FORWARD DELETE ERROR chat={chat_id} message={message_id}: {exc}", flush=True)


def _delete_probe_async(tg, chat_id, message_id):
    """Delete temporary source-inspection forwards off the copy critical path."""
    if not chat_id or not message_id:
        return
    try:
        _PROBE_DELETE_POOL.submit(_delete, tg, chat_id, message_id)
    except RuntimeError:
        _delete(tg, chat_id, message_id)


def _delete_transient_async(tg, chat_id, message_id):
    """Remove a Telegram share-service update without delaying the picker edit."""
    if not chat_id or not message_id:
        return
    try:
        _PROBE_DELETE_POOL.submit(_delete, tg, chat_id, message_id)
    except RuntimeError:
        _delete(tg, chat_id, message_id)


def cleanup_transients(tg, uid, preserve_state=False):
    """Clear result messages and, unless requested otherwise, cancel stale flow state.

    handle_message runs for every incoming update, so it must preserve an active
    /copy_messages conversation while processing destination/source selection messages.
    Navigation callbacks use the default and cancel stale prompts/state.
    """
    uid = int(uid)
    with _LOCK:
        message_ids = list(_RESULT_MESSAGES.pop(uid, []) or [])
        state = _STATES.get(uid)
        if state and not preserve_state:
            cancel_event = state.get("cancel_event")
            if cancel_event is not None:
                cancel_event.set()
            message_ids.extend(list(state.get("bot_messages") or []))
            if _STATES.get(uid) is state:
                _STATES.pop(uid, None)
    for mid in dict.fromkeys(int(value) for value in message_ids if int(value or 0) > 0):
        _delete(tg, uid, mid)


def _cleanup(tg, uid, state, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    progress_mid = int(state.get("progress_message_id") or 0)
    for message_id in list(state.get("bot_messages") or []):
        if progress_mid and int(message_id or 0) == progress_mid:
            continue
        _delete(tg, uid, message_id)
    state["bot_messages"] = [progress_mid] if progress_mid else []


def _dismiss_reply_keyboard(tg, uid):
    """Dismiss persistent ReplyKeyboardMarkup without leaving a helper message."""
    result = tg("sendMessage", {"chat_id": int(uid), "text": "\u2063", "reply_markup": {"remove_keyboard": True}})
    if result.get("ok"):
        _delete(tg, uid, int((result.get("result") or {}).get("message_id") or 0))


def _prompt(tg, uid, state, text, reply_markup=None):
    if state.get("step") == "destination":
        return _destination_prompt(tg, uid, state, text)
    payload = {"chat_id": int(uid), "text": "<i>" + html.escape(str(text or "")) + "</i>", "parse_mode": "HTML"}
    if reply_markup is not None and reply_markup != {"remove_keyboard": True}:
        payload["reply_markup"] = reply_markup
    progress_mid = int(state.get("progress_message_id") or 0)
    if progress_mid:
        edit_payload = dict(payload, message_id=progress_mid)
        result = tg("editMessageText", edit_payload)
        if result.get("ok") or "message is not modified" in str(result.get("description") or "").lower():
            if not state.get("queue_mode") and (reply_markup is None or reply_markup == {"remove_keyboard": True}):
                _dismiss_reply_keyboard(tg, uid)
            return result if result.get("ok") else {"ok": True, "result": {"message_id": progress_mid}}
        print(f"FORWARD PANEL EDIT FAILED uid={uid} message_id={progress_mid}: {result}", flush=True)
        if state.get("queue_mode") and "message to edit not found" not in str(result.get("description", "")).lower():
            return result
        # Remove the stale panel before replacing it and update the tracked ID.
        _delete(tg, uid, progress_mid)
        state["progress_message_id"] = 0
        state["bot_messages"] = [int(mid) for mid in state.get("bot_messages") or [] if int(mid or 0) != progress_mid]
    if not state.get("queue_mode") and (reply_markup is None or reply_markup == {"remove_keyboard": True}):
        payload["reply_markup"] = {"remove_keyboard": True}
    result = tg("sendMessage", payload)
    if result.get("ok"):
        message_id = int((result.get("result") or {}).get("message_id") or 0)
        if message_id:
            state["progress_message_id"] = message_id
            if message_id not in state.setdefault("bot_messages", []):
                state["bot_messages"].append(message_id)
    else:
        print(f"FORWARD PROMPT FAILED uid={uid}: {result}", flush=True)
    return result



def _exit_destination_picker(tg, uid, state, incoming_mid=None):
    """Delete picker panel/anchor and dismiss its persistent keyboard."""
    ids = set(int(mid or 0) for mid in (state.get("bot_messages") or []))
    ids.update((int(state.get("destination_prompt_id") or 0), int(state.get("destination_keyboard_message_id") or 0), int(state.get("progress_message_id") or 0)))
    if incoming_mid:
        ids.add(int(incoming_mid))
    for mid in sorted(ids):
        if mid > 0:
            _delete(tg, uid, mid)
    state["bot_messages"] = []
    state.pop("destination_prompt_id", None)
    state.pop("destination_keyboard_message_id", None)
    state.pop("progress_message_id", None)
    result = tg("sendMessage", {"chat_id": int(uid), "text": "Keyboard dismissed.", "reply_markup": {"remove_keyboard": True}})
    if result.get("ok"):
        _delete(tg, uid, int((result.get("result") or {}).get("message_id") or 0))

def _destination_keyboard(state):
    return _destination_picker.keyboard(state)


def _destination_prompt(tg, uid, state, notice, incoming_mid=None):
    if incoming_mid:
        _delete(tg, uid, incoming_mid)
    return _destination_picker.show(
        tg, uid, state, notice,
        destinations=state.get("destinations") or [],
        prompt_id_key="destination_prompt_id",
        tracked_ids_key="bot_messages",
    )


def _forwarded_chat_target(msg):
    """Return a visible forwarded channel/group as a destination candidate."""
    origin = msg.get("forward_origin") or {}
    source = {}
    forced_type = ""
    if isinstance(origin, dict) and origin.get("type") == "channel":
        source = origin.get("chat") or {}
        forced_type = "channel"
    elif isinstance(origin, dict) and origin.get("type") == "chat":
        source = origin.get("sender_chat") or {}
        forced_type = "group"
    if not source:
        source = msg.get("forward_from_chat") or {}
    source_id = source.get("id")
    source_type = str(source.get("type") or forced_type).lower()
    if source_type != "channel" and source_type not in {"group", "supergroup"} and not (forced_type == "group" and source_id is not None):
        return None
    try:
        source_id = int(source_id)
    except (TypeError, ValueError):
        return None
    return source_id or None


def _source_channel_message(msg, tg=None):
    """Resolve a forwarded post or a public/private Telegram message link."""
    origin = msg.get("forward_origin")
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        chat_id = chat.get("id")
        message_id = origin.get("message_id")
    else:
        # Compatibility with older Bot API updates.
        chat = msg.get("forward_from_chat") or {}
        chat_id = chat.get("id")
        message_id = msg.get("forward_from_message_id")
    try:
        if chat_id is not None and message_id is not None:
            return int(chat_id), int(message_id)
    except (TypeError, ValueError):
        pass

    # A link can be plain text, a caption, or the hidden URL of a text_link entity.
    candidates = [str(msg.get("text") or ""), str(msg.get("caption") or "")]
    for field in ("entities", "caption_entities"):
        for entity in msg.get(field) or []:
            if isinstance(entity, dict) and entity.get("type") == "text_link" and entity.get("url"):
                candidates.append(str(entity["url"]))
    link_pattern = re.compile(
        r"(?:https?://)?(?:www[.]?)?(?:t[.]me|telegram[.]me)/"
        r"(?:(?:s/)?(?P<username>[A-Za-z0-9_]{5,})|c/(?P<private_id>[0-9]+))/"
        r"(?P<message_id>[0-9]+)(?:[/?#][^ ]*)?",
        re.IGNORECASE,
    )
    for candidate in candidates:
        match = link_pattern.search(candidate)
        if not match:
            continue
        try:
            linked_message_id = int(match.group("message_id"))
            private_id = match.group("private_id")
            if private_id:
                # Telegram's /c/ links omit the -100 channel ID prefix.
                linked_chat_id = int("-100" + private_id)
            else:
                username = match.group("username")
                if not callable(tg):
                    continue
                chat_result = tg("getChat", {"chat_id": "@" + username})
                if not chat_result.get("ok"):
                    continue
                linked_chat_id = int((chat_result.get("result") or {}).get("id") or 0)
            if linked_chat_id:
                return linked_chat_id, linked_message_id
        except (TypeError, ValueError):
            continue
    return None, None


def _forwarded_source_message(msg):
    """Return source IDs only when this message is genuinely forwarded from a channel."""
    origin = msg.get("forward_origin") or {}
    if isinstance(origin, dict) and origin.get("type") == "channel":
        chat = origin.get("chat") or {}
        chat_id, message_id = chat.get("id"), origin.get("message_id")
    else:
        chat = msg.get("forward_from_chat") or {}
        chat_id, message_id = chat.get("id"), msg.get("forward_from_message_id")
    try:
        if str(chat.get("type") or "channel") not in {"channel", "group", "supergroup"}:
            return None
        chat_id, message_id = int(chat_id), int(message_id)
        return (chat_id, message_id) if chat_id and message_id else None
    except (TypeError, ValueError):
        return None


def _is_missing_source_error(error):
    """Identify source messages that Telegram definitively cannot copy or forward."""
    message = str(error or "").lower()
    # Telegram's copyMessage may reject service/pinned notifications with this
    # wording even when the source message ID is otherwise valid. Treat this as
    # a per-message skip, never as a range-stopping failure.
    if "can't be copied" in message or "cannot be copied" in message:
        return True
    return any(phrase in message for phrase in (
        "message to forward not found",
        "message to copy not found",
        "message_id_invalid",
        "message identifier is not specified",
        "message not found",
        "message does not exist",
        "message can't be forwarded",
        "message cannot be forwarded",
        "message was deleted",
        "message is unavailable",
        "message unavailable",
    ))


def _inspect_source_markup(tg, probe_chat_id, source_chat_id, source_message_id, cancel_event=None, retries=3, retry_delay=1, cache_chat_id=None, cache_message_id=None):
    """Inspect each source post in the admin DM and return its exact inline keyboard.

    A successful probe with no inline keyboard is different from a failed probe.
    Every temporary forwarded probe is deleted before returning or retrying.
    """
    if not probe_chat_id:
        return None, False, "Admin DM is unavailable for source inspection."
    last_error = "Telegram could not inspect the source message."
    for attempt in range(int(retries) + 1):
        if cancel_event is not None and cancel_event.is_set():
            return None, False, "Cancelled."
        probe_message_id = 0
        try:
            probe = tg("forwardMessage", {
                "chat_id": int(probe_chat_id),
                "from_chat_id": int(source_chat_id),
                "message_id": int(source_message_id),
            })
            if probe.get("ok"):
                forwarded = probe.get("result") or {}
                probe_message_id = int(forwarded.get("message_id") or 0)
                markup = forwarded.get("reply_markup")
                keyboard = markup.get("inline_keyboard") if isinstance(markup, dict) else None
                if keyboard:
                    recovered = {"inline_keyboard": keyboard}
                    key = (int(cache_chat_id or source_chat_id), int(cache_message_id or source_message_id))
                    with _LOCK:
                        _SOURCE_MARKUP_CACHE[key] = recovered
                    return recovered, True, ""
                return None, True, ""
            last_error = str(probe.get("description") or "Telegram could not inspect the source message.")
            # Telegram blocks forwarding some messages (including protected
            # content). The probe is only for reading the keyboard; it must
            # not prevent copyMessage from delivering a copyable sticker/post.
            normalized_error = last_error.lower()
            if "message can't be forwarded" in normalized_error or "message cannot be forwarded" in normalized_error:
                fallback_markup = _cached_source_markup(
                    cache_chat_id or source_chat_id,
                    cache_message_id or source_message_id,
                )
                return fallback_markup, True, ""
            # A deleted source is definitive; retrying the same probe cannot
            # make it reappear and only delays the remaining range.
            if _is_missing_source_error(last_error):
                return None, False, last_error[:240]
        except Exception as exc:
            last_error = str(exc) or "Telegram source inspection failed."
        finally:
            if probe_message_id:
                _delete_probe_async(tg, probe_chat_id, probe_message_id)
        if attempt < int(retries):
            if cancel_event is not None:
                if cancel_event.wait(int(retry_delay)):
                    return None, False, "Cancelled."
            else:
                time.sleep(int(retry_delay))
    return None, False, last_error[:240]


def _recover_source_markup(tg, probe_chat_id, source_chat_id, source_message_id, cache_chat_id=None, cache_message_id=None):
    """Backward-compatible single-attempt keyboard lookup."""
    markup, ok, _ = _inspect_source_markup(
        tg, probe_chat_id, source_chat_id, source_message_id,
        retries=0, cache_chat_id=cache_chat_id, cache_message_id=cache_message_id,
    )
    return markup if ok else None


def _send_range(tg, source_chat_id, first_id, last_id, destination_id, cancel_event=None, probe_chat_id=None):
    """Inspect and copy every selected message sequentially; stop rather than skip on failure."""
    copied = 0
    records = []
    explicit_ids = isinstance(first_id, (list, tuple))
    if explicit_ids:
        source_ids = list(first_id)
    else:
        first_id, last_id = int(first_id), int(last_id)
        source_ids = range(first_id, last_id + 1)

    for source_item in source_ids:
        if cancel_event is not None and cancel_event.is_set():
            break
        if isinstance(source_item, dict):
            source_message_id = int(source_item.get("message_id") or 0)
            copy_chat_id = int(source_item.get("copy_chat_id") or source_chat_id)
            markup_chat_id = int(source_item.get("markup_chat_id") or source_chat_id)
            markup_message_id = int(source_item.get("markup_message_id") or source_message_id)
        else:
            source_message_id = int(source_item)
            copy_chat_id = int(source_chat_id)
            markup_chat_id = int(source_chat_id)
            markup_message_id = source_message_id

        # Always inspect this exact source message in the admin DM first. The
        # temporary forward is only for reading reply_markup; destination
        # delivery below exclusively uses copyMessage.
        if probe_chat_id:
            source_markup, inspected, inspect_error = _inspect_source_markup(
                tg, probe_chat_id, copy_chat_id, source_message_id,
                cancel_event=cancel_event, retries=3, retry_delay=1,
                cache_chat_id=markup_chat_id, cache_message_id=markup_message_id,
            )
            if not inspected:
                if inspect_error == "Cancelled.":
                    return copied, records
                if _is_missing_source_error(inspect_error):
                    records.append({
                        "source_message_id": source_message_id,
                        "ok": False,
                        "skipped": True,
                        "halted": False,
                        "destination_message_id": None,
                        "keyboard_status": "not_available",
                        "error": "Source message was already deleted; skipped.",
                    })
                    continue
                records.append({
                    "source_message_id": source_message_id,
                    "ok": False,
                    "skipped": False,
                    "halted": True,
                    "destination_message_id": None,
                    "keyboard_status": "not_available",
                    "error": "Source inspection failed after 3 retries: " + inspect_error,
                })
                break
        else:
            source_markup = _cached_source_markup(markup_chat_id, markup_message_id)
            if isinstance(source_item, dict):
                source_markup = source_markup or source_item.get("reply_markup")

        copy_payload = {
            "chat_id": int(destination_id),
            "from_chat_id": copy_chat_id,
            "message_id": source_message_id,
        }
        if source_markup and source_markup.get("inline_keyboard"):
            copy_payload["reply_markup"] = _preserve_inline_button_labels(source_markup)

        last_error = "Telegram rejected the copy request."
        delivered = False
        while True:  # Retry explicit rejections only, without consuming a failure budget.
            if cancel_event is not None and cancel_event.is_set():
                return copied, records
            try:
                with telegram_limits.cancellable(cancel_event):
                    result = tg("copyMessage", copy_payload)
            except telegram_limits.OperationCancelled:
                return copied, records
            except Exception as exc:
                result = {"ok": False, "description": str(exc) or "Telegram copy request failed."}
            if result.get("ok"):
                destination_message_id = int((result.get("result") or {}).get("message_id") or 0)
                if not destination_message_id:
                    last_error = "Telegram returned no destination message ID."
                else:
                    copied += 1
                    records.append({
                        "source_message_id": source_message_id,
                        "ok": True,
                        "destination_message_id": destination_message_id,
                        "keyboard_status": "restored" if source_markup else "not_available",
                        "error": "",
                    })
                    delivered = True
                    break
            else:
                last_error = str(result.get("description") or last_error)
                if _is_missing_source_error(last_error):
                    records.append({
                        "source_message_id": source_message_id,
                        "ok": False,
                        "skipped": True,
                        "halted": False,
                        "destination_message_id": None,
                        "keyboard_status": "restored" if source_markup else "not_available",
                        "error": "Source message was already deleted; skipped.",
                    })
                    delivered = True  # Continue to the next selected source ID.
                    break
            retry_wait = telegram_limits.rejected(result) if isinstance(result, dict) else None
            if retry_wait is None:
                break
            if cancel_event is not None:
                if cancel_event.wait(retry_wait):
                    return copied, records
            else:
                time.sleep(retry_wait)

        if not delivered:
            records.append({
                "source_message_id": source_message_id,
                "ok": False,
                "skipped": False,
                "halted": True,
                "destination_message_id": None,
                "keyboard_status": "restored" if source_markup else "not_available",
                "error": "Copy was not confirmed. Range stopped here: " + last_error[:240],
            })
            print(
                f"FORWARD RANGE HALTED source={copy_chat_id} message={source_message_id} "
                f"destination={destination_id}: {last_error}",
                flush=True,
            )
            break

    return copied, records

def _run_copy_job(tg, uid, state, source_chat_id, first_id, last_id, destination_ids):
    """Copy the selected source posts to every selected destination."""
    cancel_event = state["cancel_event"]
    try:
        destinations = list(state.get("destinations") or [])
        if not destinations:
            raw_ids = destination_ids if isinstance(destination_ids, (list, tuple)) else [destination_ids]
            fallback_title = str(state.get("destination_title") or "")
            destinations = [
                {"id": int(value), "title": fallback_title if len(raw_ids) == 1 and fallback_title else str(value)}
                for value in raw_ids
            ]
        total_copied = total_failed = total_unavailable = 0
        lines = ["📊 Reports", "Copy task complete.", f"Source: {state.get('source_title') or state['source_chat_id']}"]
        for destination in destinations:
            if cancel_event.is_set():
                break
            dest_id = int(destination.get("id") or destination.get("chat_id") or 0)
            copied, records = _send_range(tg, source_chat_id, first_id, last_id, dest_id, cancel_event, probe_chat_id=uid)
            if cancel_event.is_set():
                break
            failed = sum(1 for item in records if not item["ok"] and not item.get("skipped"))
            unavailable = sum(1 for item in records if item.get("skipped"))
            total_copied += copied
            total_failed += failed
            total_unavailable += unavailable
            blocked = next((item for item in records if item.get("halted")), None)
            lines.extend(["", f"Destination: {destination.get('title') or dest_id}", f"Delivered: {copied}", f"Failed: {failed}", f"Unavailable: {unavailable}"])
            if blocked:
                lines.append(f"STOPPED at source message {blocked['source_message_id']}: {blocked['error']}")
                break
        if cancel_event.is_set():
            print(f"FORWARD CANCELLED uid={uid} copied_before_stop={total_copied}", flush=True)
            return
        lines.extend(["", f"Total delivered: {total_copied}", f"Total failed: {total_failed}", f"Total unavailable: {total_unavailable}"])
        chunks = ["\n".join(lines)]
        result_ids = []
        processing_mid = int(state.get("processing_message_id") or 0)
        for index, chunk in enumerate(chunks):
            sent = {"ok": False}
            if index == 0 and processing_mid:
                sent = tg("editMessageText", {"chat_id": uid, "message_id": processing_mid, "text": chunk})
                # If the panel is stale/uneditable, still deliver the completion report.
            if not sent.get("ok"):
                payload = {"chat_id": uid, "text": chunk}
                if index == len(chunks) - 1:
                    payload["reply_markup"] = {"remove_keyboard": True}
                sent = tg("sendMessage", payload)
            if sent.get("ok"):
                result_mid = int((sent.get("result") or {}).get("message_id") or 0)
                if result_mid:
                    result_ids.append(result_mid)
        with _LOCK:
            _RESULT_MESSAGES[int(uid)] = result_ids
    except Exception as exc:
        print(f"FORWARD COPY JOB ERROR uid={uid}: {exc}", flush=True)
        if not cancel_event.is_set():
            sent = tg("sendMessage", {"chat_id": uid, "text": "Copy failed. Check logs and retry.", "reply_markup": {"remove_keyboard": True}})
            if sent.get("ok"):
                with _LOCK:
                    _RESULT_MESSAGES[int(uid)] = [int((sent.get("result") or {}).get("message_id") or 0)]
    finally:
        for local_mid in list(state.get("local_source_message_ids") or []):
            _delete(tg, uid, local_mid)
        with _LOCK:
            if _STATES.get(uid) is state:
                _STATES.pop(uid, None)

def handle_message(msg, tg, is_admin, admin_ids):
    chat = msg.get("chat") or {}
    uid = int((msg.get("from") or {}).get("id") or 0)
    cid = int(chat.get("id") or 0)
    mid = int(msg.get("message_id") or 0)
    text = str(msg.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""

    with _LOCK:
        state = _STATES.get(uid)
        if command == "/reset" and state:
            state["count"] = 0
            _delete(tg, cid, mid)
            _prompt(tg, uid, state, "✅ Pending count variables reset.")
            return True

        if command == "/copy_messages":
            if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
                if chat.get("type") == "private" and cid:
                    tg("sendMessage", {"chat_id": cid, "text": "⛔ Only configured admins can use /copy_messages."})
                return True
            if state:
                cancel_event = state.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                _cleanup(tg, uid, state)
            _delete(tg, cid, mid)
            state = {"step": "destination", "queue_mode": True, "bot_messages": [], "destinations": [], "destination_ids": []}
            _STATES[uid] = state
            if copy_queue.restore(tg, uid, state):
                return True
            previous = copy_queue.last_destinations(uid)
            if previous:
                import secrets
                state.update(step="choose_destination", token=secrets.token_hex(12), destinations=previous)
                _prompt(tg, uid, state, "Next task? Last: " + copy_queue.destination_label(previous),
                        {"inline_keyboard": copy_queue.choices(state["token"])})
                return True
            _destination_prompt(
                tg, uid, state,
                "Select CHANNEL or GROUP destinations. The bot must be an admin with Post Messages permission in each destination.",
            )
            return True

        if not state:
            return False

        # This workflow is deliberately private-chat only. Let unrelated commands
        # through, but make /cancel and /stop reliably terminate the active flow.
        if chat.get("type") != "private" or uid not in admin_ids or not is_admin(uid):
            return False
        if command in {"/cancel", "/stop"} or text.lower() in {"cancel", "stop"}:
            cancel_event = state.get("cancel_event")
            if cancel_event is not None:
                cancel_event.set()
            if state.get("queue_mode") and not msg.get("superseding_workflow"):
                # Only private direct inputs can be discarded here. A range
                # references the original posts and must never be deleted.
                inputs = {e["message_id"] for e in state.get("source_message_ids", []) if isinstance(e, dict)}
                for task in copy_queue.tasks(uid):
                    if task["source"] == uid and isinstance(task["first"], list):
                        inputs.update(e["message_id"] for e in task["first"])
                copy_queue.clear(uid)
                for input_id in inputs:
                    _delete(tg, uid, input_id)
            _cleanup(tg, uid, state, mid)
            # _cleanup intentionally preserves the active progress panel; cancel
            # the destination picker completely instead of leaving that panel behind.
            leftover_panel = int(state.get("progress_message_id") or 0)
            if leftover_panel:
                _delete(tg, uid, leftover_panel)
            for local_mid in list(state.get("local_source_message_ids") or []):
                _delete(tg, uid, local_mid)
            _STATES.pop(uid, None)
            message = (
                "Copy cancellation requested. Any Telegram copy already in progress may finish; no further messages will be copied."
                if state.get("step") == "copying"
                else "Copy cancelled."
            )
            tg("sendMessage", {"chat_id": cid, "text": message, "reply_markup": {"remove_keyboard": True}})
            return True
        if state.get("step") == "finished":
            _STATES.pop(uid, None)
            return False
        if state.get("step") == "queue_confirm" and not command:
            if text.casefold() == "start":
                copy_queue.start(tg, uid, state, _send_range)
                _delete(tg, cid, mid)
                return True
            copy_queue.next_task(tg, uid, state, False)
        if command and not (command == "/done" and state.get("step") == "messages"):
            if state.get("step") == "destination":
                _exit_destination_picker(tg, uid, state, mid)
                _STATES.pop(uid, None)
            return False

        if state.get("step") == "destination":
            shared_chat = msg.get("chat_shared") or {}
            request_ids = state.get("request_ids") or {}
            if text.lower() == "confirm":
                if not state.get("destinations"):
                    _delete(tg, cid, mid)
                    _prompt(tg, uid, state, "Please select at least one destination first.", _destination_keyboard(state))
                    return True
                # Retain the destination selection panel and edit it into the source prompt.
                # Remove only the keyboard anchor, then hide the persistent keyboard.
                anchor_mid = int(state.get("destination_keyboard_message_id") or 0)
                if anchor_mid:
                    _delete(tg, uid, anchor_mid)
                state["bot_messages"] = [int(value) for value in state.get("bot_messages") or [] if int(value or 0) != anchor_mid]
                state.pop("destination_keyboard_message_id", None)
                if mid:
                    _delete(tg, uid, mid)
                _dismiss_reply_keyboard(tg, uid)
                state["step"] = "source"
                _prompt(
                    tg, uid, state,
                    "Send the first source message. Forward the FIRST and LAST posts for a range, or send messages directly and use /done to save. Tap Start to deliver the queue.",
                    {"remove_keyboard": True},
                )
                return True
            shared_request_id = int(shared_chat.get("request_id") or 0) if shared_chat else 0
            valid_request_ids = {
                int(request_ids.get("channel") or -1),
                int(request_ids.get("group") or -1),
            }
            if shared_chat and shared_chat.get("chat_id") is not None:
                # Telegram can deliver a chat_shared update from a still-visible
                # older picker keyboard after request IDs have been refreshed.
                # The workflow is admin-only and destination permissions are
                # checked below, so don't silently discard a valid selection
                # solely because its request_id is stale.
                if shared_request_id not in valid_request_ids:
                    print(
                        f"FORWARD CHAT_SHARED REQUEST_ID MISMATCH uid={uid} "
                        f"request_id={shared_request_id} expected={sorted(valid_request_ids)}",
                        flush=True,
                    )
                selected_id = shared_chat.get("chat_id")
            else:
                selected_id = _forwarded_chat_target(msg)
            if selected_id is None:
                print(
                    f"FORWARD DESTINATION NOT RESOLVED uid={uid} "
                    f"chat_shared={bool(shared_chat)} text={text[:80]!r}",
                    flush=True,
                )
                if text.lower() in {"back", "cancel"}:
                    _exit_destination_picker(tg, uid, state, mid)
                    _STATES.pop(uid, None)
                    tg("sendMessage", {"chat_id": cid, "text": "Copy cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            try:
                selected_id = int(selected_id)
                if any(int(item.get("id") or 0) == selected_id for item in state.get("destinations") or []):
                    _delete(tg, cid, mid)
                    _prompt(tg, uid, state, "Destination already added. Select another or tap Confirm.")
                    return True
                if len(state.get("destinations") or []) >= 10:
                    _delete(tg, cid, mid)
                    _prompt(tg, uid, state, "Maximum 10 destinations. Tap Confirm to continue.")
                    return True
                ok, error = _bot_admin_check(tg, selected_id, require_post=True)
                if not ok:
                    _delete(tg, cid, mid)
                    _prompt(tg, uid, state, "Destination permission failed: " + error + " Select a channel or group where the bot can post.")
                    return True
                # Chat picker payload already provides title; skip a redundant getChat call.
                title = str(shared_chat.get("title") or shared_chat.get("username") or selected_id)
                state.setdefault("destinations", []).append({"id": selected_id, "title": title})
                state["destination_ids"] = [int(item["id"]) for item in state["destinations"]]
            except (TypeError, ValueError):
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "Telegram returned an invalid destination. Select it again.")
                return True
            _delete_transient_async(tg, cid, mid)
            _prompt(tg, uid, state, f"Added destination: {title}. Select more destinations or tap Confirm. ({len(state['destinations'])}/10)", _destination_keyboard(state))
            return True

        if state.get("step") == "source":
            forwarded_source = _forwarded_source_message(msg)
            if forwarded_source:
                source_chat_id, source_message_id = forwarded_source
                ok, error = _bot_admin_check(tg, source_chat_id)
                if not ok:
                    _delete(tg, cid, mid)
                    _prompt(tg, uid, state, "Source permission failed: " + error + " Forward a source post from a channel/group where the bot is an admin.")
                    return True
                state["selection_mode"] = "range"
                state["source_chat_id"] = source_chat_id
                state["source_first_id"] = source_message_id
                source_info = tg("getChat", {"chat_id": source_chat_id})
                source_data = (source_info.get("result") or {}) if source_info.get("ok") else {}
                state["source_title"] = str(source_data.get("title") or source_data.get("username") or source_chat_id)
                state["step"] = "range_last"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "First message saved. Now forward the LAST message from the same source channel.")
                return True

            if state.get("queue_mode"):
                state.update(step="messages", selection_mode="direct", source_message_ids=[])
                return handle_message(msg, tg, is_admin, admin_ids)
            # A directly sent message (not a Telegram forward) selects the
            # immediate one-by-one copy mode. Process this very first message
            # below instead of making the admin send it a second time.
            state["selection_mode"] = "one_by_one"
            state["step"] = "messages"
            state["source_message_ids"] = []
            state["messages_received"] = 0
            state["messages_delivered"] = 0
            state["messages_failed"] = 0
            _cleanup(tg, uid, state)
            prompt_result = _prompt(
                tg, uid, state,
                "Direct-message mode is active. Each message you send here is copied immediately to every selected destination. Send /done when finished; use /cancel to stop.",
                {"remove_keyboard": True},
            )
            if prompt_result.get("ok"):
                state["progress_message_id"] = int((prompt_result.get("result") or {}).get("message_id") or 0)

        if state.get("step") == "mode":
            choice = text.strip().lower()
            if choice in {"cancel", "back"}:
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {"chat_id": cid, "text": "Copy cancelled.", "reply_markup": {"remove_keyboard": True}})
                return True
            if choice in {"one by one", "one-by-one", "one by one message"}:
                state["selection_mode"] = "one_by_one"
                state["step"] = "messages"
                state["source_message_ids"] = []
                state["messages_received"] = 0
                state["messages_delivered"] = 0
                state["messages_failed"] = 0
                _cleanup(tg, uid, state, mid)
                prompt_result = _prompt(tg, uid, state, "Send or forward posts here one by one. Each post is copied immediately to every selected destination. When finished, send /done. Use /cancel to stop.", {"remove_keyboard": True})
                if prompt_result.get("ok"):
                    state["progress_message_id"] = int((prompt_result.get("result") or {}).get("message_id") or 0)
                return True
            if choice == "range":
                state["selection_mode"] = "range"
                state["step"] = "range_first"
                _cleanup(tg, uid, state, mid)
                _prompt(tg, uid, state, "Forward the FIRST and LAST messages from the same source channel/group. The bot must be an admin in the source chat. Every message ID between them will be copied.", {"remove_keyboard": True})
                return True
            _delete(tg, cid, mid)
            return True

        if state.get("step") == "range_first":
            source_chat_id, source_message_id = _source_channel_message(msg, tg)
            if source_chat_id is None:
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "Please forward the original FIRST message with source details visible.")
                return True
            ok, error = _bot_admin_check(tg, source_chat_id)
            if not ok:
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "Source permission failed: " + error)
                return True
            state["source_chat_id"] = source_chat_id
            state["source_first_id"] = source_message_id
            source_info = tg("getChat", {"chat_id": source_chat_id})
            source_data = (source_info.get("result") or {}) if source_info.get("ok") else {}
            state["source_title"] = str(source_data.get("title") or source_data.get("username") or source_chat_id)
            state["step"] = "range_last"
            _cleanup(tg, uid, state, mid)
            _prompt(tg, uid, state, "First message saved. Now forward the LAST message from the same source.")
            return True

        if state.get("step") == "range_last":
            source_chat_id, source_message_id = _source_channel_message(msg, tg)
            if source_chat_id is None or source_chat_id != int(state.get("source_chat_id") or 0):
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "Forward the LAST message from the same source channel/group.")
                return True
            first_id = int(state.get("source_first_id") or 0)
            if source_message_id < first_id:
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "Last message ID is earlier than the first. Forward the correct LAST message.")
                return True
            if state.get("queue_mode"):
                copy_queue.save(tg, uid, state, source_message_id)
                _delete(tg, uid, mid)
                return True
            _cleanup(tg, uid, state, mid)
            state["step"] = "copying"
            state["cancel_event"] = threading.Event()
            processing = _prompt(tg, uid, state, "Processing...")
            state["processing_message_id"] = int((processing.get("result") or {}).get("message_id") or 0) if processing.get("ok") else 0
            worker = threading.Thread(
                target=_run_copy_job,
                args=(tg, uid, state, state["source_chat_id"], first_id, source_message_id, state.get("destination_ids") or [state["destination_id"]]),
                daemon=True, name=f"forward-range-{uid}",
            )
            state["worker"] = worker
            worker.start()
            return True

        if state.get("step") == "messages" and state.get("queue_mode"):
            if command == "/done":
                copy_queue.save(tg, uid, state, done_id=mid)
                _delete(tg, cid, mid)
                return True
            entries = state["source_message_ids"]
            if mid and not any(e["message_id"] == mid for e in entries):
                chat_id, source_mid = _source_channel_message(msg)
                entries.append({"message_id": mid, "copy_chat_id": uid,
                                "markup_chat_id": chat_id or uid, "markup_message_id": source_mid or mid,
                                "reply_markup": msg.get("reply_markup")})
            label = "message" if len(entries) == 1 else "messages"
            _prompt(tg, uid, state, f"{len(entries)} {label} selected. Send more or use /done to save this task.")
            return True

        if state.get("step") == "messages" and command == "/done":
            if state.get("selection_mode") == "one_by_one":
                received = int(state.get("messages_received") or 0)
                delivered = int(state.get("messages_delivered") or 0)
                failed = int(state.get("messages_failed") or 0)
                _cleanup(tg, uid, state, mid)
                _STATES.pop(uid, None)
                tg("sendMessage", {
                    "chat_id": cid,
                    "text": "Copy complete.\nMessages received: {}\nDelivered to all destinations: {}\nPartial/failed: {}".format(received, delivered, failed),
                    "reply_markup": {"remove_keyboard": True},
                })
                return True
            source_ids = list(state.get("source_message_ids") or [])
            if not source_ids:
                _delete(tg, cid, mid)
                _prompt(tg, uid, state, "No source messages have been selected yet. Forward the posts you want to publish, then send /done.", {"remove_keyboard": True})
                return True
            _cleanup(tg, uid, state, mid)
            state["step"] = "copying"
            state["cancel_event"] = threading.Event()
            processing = tg("sendMessage", {"chat_id": uid, "text": f"Processing {len(source_ids)} selected message(s)..."})
            state["processing_message_id"] = int((processing.get("result") or {}).get("message_id") or 0) if processing.get("ok") else 0
            worker = threading.Thread(
                target=_run_copy_job,
                args=(tg, uid, state, state["source_chat_id"], source_ids, None, state.get("destination_ids") or [state["destination_id"]]),
                daemon=True,
                name=f"forward-copy-{uid}",
            )
            state["worker"] = worker
            worker.start()
            return True

        if state.get("step") == "messages":
            # One-by-one mode copies each message the admin sends to this bot
            # immediately. The message's origin/copy_messages metadata is irrelevant.
            # Keep the admin's message intact and copy it directly to every
            # configured destination, without waiting for /done.
            if mid <= 0:
                return True
            destinations = list(state.get("destinations") or [])
            if not destinations:
                _prompt(tg, uid, state, "No destinations are configured. Cancel and start /copy_messages again.")
                return True

            failures = []
            delivered = 0

            # The private-chat copy of a forwarded channel post usually does not
            # include its original inline keyboard in the incoming update. Keep
            # copyMessage as the content-copy operation, but restore the exact
            # source inline keyboard from the source-message cache/database.
            source_chat_id, source_message_id = _source_channel_message(msg, tg)
            source_markup = None
            if source_chat_id is not None and source_message_id is not None:
                source_markup = _cached_source_markup(source_chat_id, source_message_id)
            else:
                # If the admin sends a message that already carries an inline
                # keyboard, preserve that markup too.
                markup = msg.get("reply_markup")
                if isinstance(markup, dict) and markup.get("inline_keyboard"):
                    source_markup = {"inline_keyboard": markup["inline_keyboard"]}

            for destination in destinations:
                dest_id = int(destination.get("id") or destination.get("chat_id") or 0)
                copy_payload = {
                    "chat_id": dest_id,
                    "from_chat_id": cid,
                    "message_id": mid,
                }
                if source_markup and source_markup.get("inline_keyboard"):
                    copy_payload["reply_markup"] = _preserve_inline_button_labels(source_markup)
                result = tg("copyMessage", copy_payload)
                if result.get("ok"):
                    delivered += 1
                else:
                    description = str(result.get("description") or "Telegram copy failed")
                    failures.append(f"{destination.get('title') or dest_id}: {description[:120]}")
                    print(
                        f"FORWARD INSTANT COPY FAILED uid={uid} message={mid} "
                        f"source={source_chat_id}:{source_message_id} destination={dest_id}: {result}",
                        flush=True,
                    )

            # Never remove the user's source message while any destination
            # failed: it stays available for retry/debugging. Delete only after
            # Telegram confirms successful delivery to every selected destination.
            if not failures and delivered == len(destinations):
                _delete(tg, cid, mid)

            state["messages_received"] = int(state.get("messages_received") or 0) + 1
            if not failures and delivered == len(destinations):
                state["messages_delivered"] = int(state.get("messages_delivered") or 0) + 1
            else:
                state["messages_failed"] = int(state.get("messages_failed") or 0) + 1
            if failures:
                summary = f"Message {state['messages_received']}: delivered to {delivered}/{len(destinations)} destinations. Original message kept because delivery was incomplete."
                summary += "\n" + "\n".join(failures[:5])
            else:
                summary = f"Message {state['messages_received']} delivered to all {delivered} destinations."
            summary += "\nTotal messages: {} | Complete: {} | Partial/failed: {}".format(
                state["messages_received"], state["messages_delivered"], state["messages_failed"]
            )
            summary += "\nSend the next message or /done to finish."
            progress_mid = int(state.get("progress_message_id") or 0)
            if progress_mid:
                updated = tg("editMessageText", {"chat_id": uid, "message_id": progress_mid, "text": summary})
                if not updated.get("ok"):
                    prompt_result = _prompt(tg, uid, state, summary, {"remove_keyboard": True})
                    if prompt_result.get("ok"):
                        state["progress_message_id"] = int((prompt_result.get("result") or {}).get("message_id") or 0)
            else:
                prompt_result = _prompt(tg, uid, state, summary, {"remove_keyboard": True})
                if prompt_result.get("ok"):
                    state["progress_message_id"] = int((prompt_result.get("result") or {}).get("message_id") or 0)
            return True

        return False

def handle_callback(cq, tg, is_admin, admin_ids):
    uid = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    chat = message.get("chat") or {}
    if uid not in admin_ids or not is_admin(uid) or chat.get("id") != uid or chat.get("type") != "private":
        return False
    with _LOCK:
        state = _STATES.get(uid) or {}
        data = cq.get("data", "")
        if (state.get("step") not in ("queue_confirm", "finished", "choose_destination") or not state.get("token")
                or message.get("message_id") != state.get("progress_message_id")):
            return False
        if data == "copyq:start:" + state["token"]:
            copy_queue.start(tg, uid, state, _send_range)
        elif data == "copyq:same:" + state["token"]:
            for destination in state["destinations"]:
                ok, error = _bot_admin_check(tg, int(destination["id"]), require_post=True)
                if not ok:
                    tg("sendMessage", {"chat_id": uid, "text": "Cannot reuse destination: " + error})
                    return True
            copy_queue.next_task(tg, uid, state, False)
            _prompt(tg, uid, state, "Using " + copy_queue.destination_label(state["destinations"])
                    + "\nForward the FIRST and LAST source posts, or send messages and use /done.")
        elif data in ("copyq:new:" + state["token"], "copyq:add:" + state["token"]):
            copy_queue.next_task(tg, uid, state, True)
            _destination_prompt(tg, uid, state, "Select destinations for the next task, then tap Confirm.")
        return True

def recover_pending(tg, is_admin, admin_ids, tracked_ids):
    """Reattach saved controls only to the currently open copy conversation."""
    for uid in admin_ids:
        if not is_admin(uid):
            continue
        with _LOCK:
            if uid in _STATES:
                continue
            tracked = tracked_ids(uid)
            if not tracked:
                continue
            saved = copy_queue.tasks(uid)
            if not saved or tracked[-1] != (uid, saved[-1]["mid"]):
                continue
            state = {"queue_mode": True, "progress_message_id": saved[-1]["mid"], "bot_messages": []}
            result = copy_queue.controls(tg, uid, state, saved)
            if result.get("ok"):
                _STATES[uid] = state
                for task in saved:
                    if task.get("done_id"):
                        _delete(tg, uid, task["done_id"])
