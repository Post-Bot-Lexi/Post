"""MTProto-backed administrator promotion for /add_admin.

Configuration (Render environment):
    API_ID, API_HASH, MT_SESSION

The StringSession is a sensitive account credential and is never logged.
"""
import asyncio
import inspect
import os
import threading

_LOOP = None
_LOOP_THREAD = None
_CLIENT = None
_INIT_LOCK = threading.Lock()

# Telegram MTProto ChatAdminRights fields. We only grant rights the logged-in
# account is itself allowed to delegate; creator accounts can delegate all
# supported fields. Basic groups are rejected because admin promotion there is
# not supported by this flow.
_CHANNEL_RIGHTS = (
    "change_info", "post_messages", "edit_messages", "delete_messages",
    "ban_users", "invite_users", "add_admins", "anonymous", "manage_call",
    "other", "post_stories", "edit_stories", "delete_stories",
    "manage_direct_messages", "manage_welcome_messages",
)
_GROUP_RIGHTS = (
    "change_info", "delete_messages", "ban_users", "invite_users",
    "pin_messages", "add_admins", "anonymous", "manage_call", "other",
    "manage_topics", "manage_welcome_messages", "manage_ranks",
)


def _requested_rights(broadcast, creator, actor_rights, supported):
    allowed = _CHANNEL_RIGHTS if broadcast else _GROUP_RIGHTS
    # Member tags are group-only and not exposed by every MTProto layer.
    return tuple(name for name in allowed if name != "manage_ranks" or (
        name in supported and (creator or getattr(actor_rights, name, False))
    ))


def _ensure_loop():
    global _LOOP, _LOOP_THREAD
    with _INIT_LOCK:
        if _LOOP is not None and _LOOP.is_running():
            return _LOOP
        loop = asyncio.new_event_loop()

        def runner():
            asyncio.set_event_loop(loop)
            loop.run_forever()

        thread = threading.Thread(target=runner, name="mtproto-admin-loop", daemon=True)
        thread.start()
        _LOOP, _LOOP_THREAD = loop, thread
        return loop


async def _get_client():
    global _CLIENT
    if _CLIENT is not None and _CLIENT.is_connected():
        return _CLIENT
    api_id = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    session = os.environ.get("MT_SESSION", "").strip()
    if not api_id or not api_hash or not session:
        raise RuntimeError("MTProto is not configured. Set API_ID, API_HASH, and MT_SESSION in deployment environment.")
    try:
        api_id = int(api_id)
    except ValueError:
        raise RuntimeError("API_ID must be numeric.")
    from core.mtproto_limits import CoordinatedClient as TelegramClient
    from telethon.sessions import StringSession
    client = TelegramClient(StringSession(session), api_id, api_hash, flood_sleep_threshold=0)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("MTProto session is not authorized. Recreate the session locally and update MT_SESSION.")
    _CLIENT = client
    return client


async def _promote(chat_id, target_names, bot_names, user_refs):
    from telethon import functions, types
    from telethon.errors import UserNotParticipantError, FloodWaitError

    async def _telegram_call(operation, label):
        # Never skip a target on Telegram FloodWait: wait the exact server-
        # supplied duration, then retry the same operation until it succeeds
        # or a non-flood error is returned.
        while True:
            try:
                return await operation()
            except FloodWaitError as exc:
                delay = max(1, int(getattr(exc, "seconds", 1) or 1))
                print("ADDADMIN FLOOD_WAIT chat_id={} target={} wait_seconds={}".format(
                    chat_id, label, delay), flush=True)
                await asyncio.sleep(delay)


    client = await _get_client()
    chat = await client.get_entity(int(chat_id))
    if not isinstance(chat, types.Channel) or not (getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False)):
        return ["Unsupported target: select a supergroup or channel (basic groups are not supported)."]

    me = await client.get_me()
    try:
        actor_result = await _telegram_call(lambda: client(functions.channels.GetParticipantRequest(channel=chat, participant=me)), "admin-check")
        actor = actor_result.participant
    except Exception as exc:
        return ["MTProto account could not be verified as an administrator: {}".format(str(exc)[:180])]
    actor_is_creator = isinstance(actor, types.ChannelParticipantCreator)
    actor_rights = getattr(actor, "admin_rights", None)
    if not actor_is_creator and not (actor_rights and getattr(actor_rights, "add_admins", False)):
        return ["MTProto account must be the owner or an administrator with Add Administrators / Promote Members permission."]

    supported = set(inspect.signature(types.ChatAdminRights).parameters)
    allowed = _requested_rights(getattr(chat, "broadcast", False), actor_is_creator, actor_rights, supported)
    if actor_is_creator:
        granted = {name: (name != "anonymous") for name in allowed}
    else:
        granted = {name: bool(getattr(actor_rights, name, False)) for name in allowed}
    granted = {name: value for name, value in granted.items() if value}
    if not granted.get("add_admins"):
        return ["MTProto account does not have the permission to delegate Promote Members."]

    missing = set(allowed) - {"anonymous"} - granted.keys()
    unsupported = set(granted) - supported
    if missing or unsupported:
        return ["Full requested rights unavailable: " + ", ".join(sorted(missing | unsupported))]
    results = []
    for target_name in target_names:
        target_name = str(target_name).strip().lstrip("@")
        target_label = "@" + target_name
        try:
            if not __import__("re").fullmatch(r"[A-Za-z0-9_]{5,32}", target_name):
                results.append("{}: invalid username.".format(target_label))
                continue
            target = await client.get_entity("@" + target_name)
            target_label = "@" + str(getattr(target, "username", None) or target_name)
            rank = ""
            target_rights = dict(granted)
            try:
                participant_result = await _telegram_call(lambda: client(functions.channels.GetParticipantRequest(channel=chat, participant=target)), target_label)
                participant = participant_result.participant
                if isinstance(participant, types.ChannelParticipantCreator):
                    results.append("{}: owner cannot be promoted.".format(target_label))
                    continue
                if isinstance(participant, types.ChannelParticipantAdmin):
                    current = participant.admin_rights
                    if all(getattr(current, name, False) for name in granted):
                        results.append("{}: already an administrator with all requested rights.".format(target_label))
                        continue
                    rank = getattr(participant, "rank", "") or ""
                    # Preserve extra privileges and the existing title on upgrades.
                    target_rights.update({k: True for k in supported if getattr(current, k, False)})
            except UserNotParticipantError:
                # Bots cannot be invited as ordinary channel subscribers. Attempt
                # EditAdmin directly for bot targets; Telegram's admin flow adds
                # them as administrators in one operation.
                if not getattr(target, "bot", False):
                    if not granted.get("invite_users"):
                        results.append("{}: not a member; MTProto account lacks Invite Users.".format(target_label))
                        continue
                    try:
                        await _telegram_call(lambda: client(functions.channels.InviteToChannelRequest(channel=chat, users=[target])), target_label + " invite")
                    except Exception as invite_exc:
                        results.append("{}: invite failed — {}.".format(target_label, str(invite_exc)[:180]))
                        continue
            rights = types.ChatAdminRights(**target_rights)
            await _telegram_call(lambda: client(functions.channels.EditAdminRequest(
                channel=chat, user_id=target, admin_rights=rights, rank=rank)), target_label + " promote")
            verified = await _telegram_call(lambda: client(functions.channels.GetParticipantRequest(
                channel=chat, participant=target)), target_label + " verify")
            actual = getattr(verified.participant, "admin_rights", None)
            missing = sorted(name for name in target_rights if not getattr(actual, name, False))
            if missing or (rank and rank != getattr(verified.participant, "rank", None)):
                results.append(f"{target_label}: verification failed. Check rank and rights {', '.join(missing)}.")
                continue
            permission_names = ", ".join(sorted(target_rights.keys()))
            results.append("{}: promoted via MTProto with {}.".format(target_label, permission_names))
        except Exception as exc:
            results.append("{}: failed — {}.".format(target_label, str(exc)[:200]))
    return results


def promote_accounts(chat_id, target_names, bot_names=None, user_refs=None):
    """Synchronously bridge Flask's worker thread to the persistent MTProto loop."""
    loop = _ensure_loop()
    future = asyncio.run_coroutine_threadsafe(
        _promote(int(chat_id), list(target_names or []), set(bot_names or []), user_refs or {}),
        loop,
    )
    return future.result()
