"""MTProto automation for collecting links from the configured File Bots."""
import asyncio
import copy
import logging
import os
import random
import re
import time
import threading

from core.telegram_limits import check_pending

log = logging.getLogger("anime_autolinks")

HELPER_BOTS = tuple(x.strip().lstrip("@") for x in os.getenv("FILE_BOTS", "").split(",") if x.strip())
DEFAULT_LINKS_CHANNEL = int(os.getenv("LINKS_CHANNEL_ID") or 0)
PROMPT_TIMEOUT = 10
COUNT_TIMEOUT = 30
MAX_COUNT_RETRIES = 2
_RUN_LOCK = threading.Lock()


def connection_failure(exc):
    while exc:
        if isinstance(exc, (ConnectionError, TimeoutError)) or any(word in
                (type(exc).__name__ + " " + str(exc)).lower() for word in
                ("authkey", "sessionrevoked", "sessionexpired", "mt_session", "unauthorized",
                 "disconnected", "account is unavailable", "userdeactivated", "network is unreachable")):
            return True
        exc = exc.__cause__
    return False


def _read_settings():
    api_id = int(os.environ.get("API_ID", "").strip())
    api_hash = os.environ.get("API_HASH", "").strip()
    session = os.environ.get("MT_SESSION", "").strip()
    if not api_hash or not session:
        raise RuntimeError("Set API_ID, API_HASH, and MT_SESSION in Render environment.")
    channel = DEFAULT_LINKS_CHANNEL
    return api_id, api_hash, session, channel


def _message_text(message):
    if isinstance(message, str):
        return message
    return str(getattr(message, "message", None) or getattr(message, "text", None) or "")


def _message_urls(message):
    text = _message_text(message)
    urls = re.findall(r"(?:https?://|tg://|(?:www\.)?t\.me/)[^\s<>]+", text, re.I)
    for entity in getattr(message, "entities", None) or []:
        url = getattr(entity, "url", None)
        if url:
            urls.append(str(url))
    for entity in getattr(message, "caption_entities", None) or []:
        url = getattr(entity, "url", None)
        if url:
            urls.append(str(url))
    for row in getattr(message, "buttons", None) or []:
        urls.extend(str(b.url) for b in row if getattr(b, "url", None))
    return urls


def helper_link(url, names=None):
    names = HELPER_BOTS if names is None else names
    match = re.fullmatch(r"(?:https?://)?(?:www\.)?t\.me/([a-zA-Z0-9_]+)\?start=([a-zA-Z0-9_-]{1,64})", url, re.I)
    if match:
        for name in names:
            if match[1].lower() == name.lower():
                return name, f"https://t.me/{name}?start={match[2]}"
    return None


def _verified_payloads(allocation, metadata, messages, cfg=None, manual=False):
    """Strict /auto matching. Neither helper response order nor URL payloads imply an episode."""
    from features import auto, auto_config
    expected = {}
    for bot, ids in allocation.items():
        for mid in ids:
            caption = metadata[mid]
            episode, quality = auto._episode_number(caption, cfg), auto._quality(caption, cfg)
            key = (None if manual else bot, episode, quality)
            if not episode or quality not in auto_config.keys(cfg) or key in expected:
                raise RuntimeError("The processed video does not have a unique episode and quality.")
            expected[key] = mid, auto._season_number(caption, cfg)
    verified = []
    seen = {}
    matched = {}
    for message in messages:
        raw = set(_message_urls(message))
        links = {helper_link(url, allocation) for url in raw if "?start=" in url.lower()}
        if not links:
            continue
        if len(links) != 1 or None in links:
            raise RuntimeError("Ambiguous or unapproved File Bot URL.")
        bot, url = links.pop()
        text = re.sub(r"(?:https?://|tg://|(?:www\.)?t\.me/)[^\s<>]+", "", _message_text(message), flags=re.I)
        episode, quality = auto._episode_number(text, cfg), auto._quality(text, cfg)
        key = (None if manual else bot, episode, quality)
        if key not in expected:
            raise RuntimeError(f"Post {message.id}: unexpected helper or missing/unmatched labels "
                               f"({bot}, episode {episode}, quality {quality}).")
        if url in seen and seen[url] != key:
            raise RuntimeError(f"Post {message.id}: same URL reused for different episodes or qualities.")
        item = expected[key]
        source_id, season = item
        supplied = auto._season_number(text, cfg)
        if supplied is not None and season is not None and season != supplied:
            raise RuntimeError("File Bot season differs from the source video.")
        if key in matched:
            previous_url, previous_id = matched[key]
            if previous_url != url:
                raise RuntimeError(f"Posts {previous_id} and {message.id}: conflicting links for "
                                   f"episode {episode}, quality {quality}. Correct the output and retry.")
            log.warning("AUTO identical File Bot reply ignored posts=%s,%s source=%s", previous_id, message.id, source_id)
            continue
        matched[key] = url, message.id
        seen[url] = key
        verified.append({"message_id": int(message.id), "source_id": source_id, "episode": episode,
                         "quality": quality, "url": url, "text": _message_text(message)})
    missing = expected.keys() - matched.keys()
    if missing:
        labels = ", ".join(f"E{ep} {q}p" for _, ep, q in list(missing)[:12])
        raise RuntimeError(f"{len(missing)} processed videos have no verified links: {labels}")
    return verified


def _generated_link_text(link_message, source_message):
    """Keep generated link text and its original episode metadata separable."""
    parts = [_message_text(link_message).strip()]
    parts.extend(_message_urls(link_message))
    parts.append(_message_text(source_message).strip())
    return "\n".join(
        text for text in parts
        if text
    )


def _is_service_or_empty(message):
    if getattr(message, "action", None):
        return True
    return not (_message_text(message).strip() or getattr(message, "media", None))


def _link_messages(messages, bot_username):
    username = re.escape(bot_username.lstrip("@").lower())
    pattern = re.compile(r"(?:https?://)?(?:www\.)?t\.me/" + username + r"\?start=[^\s<>]+", re.I)
    return [
        message for message in messages
        if any(pattern.search(url) for url in _message_urls(message))
    ]


async def _find_prompt(client, bot, sent_at, timeout=PROMPT_TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        history = await client.get_messages(bot, limit=12)
        for message in history:
            if message.date and message.date.timestamp() < sent_at - 1:
                continue
            text = _message_text(message).lower()
            if "send me the anime episode" in text or "send me the anime" in text:
                return message
        await asyncio.sleep(0.5)
    return None


async def _find_count_panel(client, bot, sent_at, expected, timeout=COUNT_TIMEOUT):
    deadline = time.monotonic() + timeout
    latest = None
    while time.monotonic() < deadline:
        history = await client.get_messages(bot, limit=20)
        for message in history:
            if message.date and message.date.timestamp() < sent_at - 1:
                continue
            text = _message_text(message)
            match = re.search(r"Files added\s*:\s*(\d+)", text, re.I)
            if match:
                latest = message
                if int(match.group(1)) == expected:
                    return message, int(match.group(1))
        await asyncio.sleep(0.75)
    if latest:
        match = re.search(r"Files added\s*:\s*(\d+)", _message_text(latest), re.I)
        return latest, int(match.group(1)) if match else None
    return None, None


async def _start_collecting(client, bot, timeout=PROMPT_TIMEOUT):
    sent_at = time.time()
    await client.send_message(bot, "/anime")
    prompt = await _find_prompt(client, bot, sent_at, timeout)
    return sent_at, prompt


async def _collect_for_bot(client, bot, assigned, status_callback):
    expected = len(assigned)
    if not expected:
        return []
    last_error = None
    for attempt in range(MAX_COUNT_RETRIES + 1):
        try:
            sent_at, prompt = await _start_collecting(client, bot)
            if prompt is None:
                raise RuntimeError(f"{bot}: no /anime prompt within {PROMPT_TIMEOUT}s")
            for source_message in assigned:
                await client.forward_messages(bot, source_message)
                await asyncio.sleep(0.12)
            panel, actual = await _find_count_panel(client, bot, sent_at, expected)
            if panel is None or actual != expected:
                last_error = RuntimeError(
                    f"{bot}: expected {expected} collected messages, panel reported {actual!r}"
                )
                log.warning("%s count mismatch on attempt %s: expected %s, got %s",
                            bot, attempt + 1, expected, actual)
                continue
            button = None
            for row in (getattr(panel, "buttons", None) or []):
                for candidate in row:
                    if "generate links" in str(candidate.text or "").lower():
                        button = candidate
                        break
                if button:
                    break
            if button is None:
                raise RuntimeError(f"{bot}: count panel has no Generate Links button")
            await button.click()
            status_callback(f"{bot}: generation started ({expected} items).")
            return [bot, expected, panel.id, sent_at]
        except Exception as exc:
            last_error = exc
            log.exception("Collection attempt %s failed for %s", attempt + 1, bot)
    raise RuntimeError(str(last_error or f"{bot}: collection failed"))


async def _forward_range_message(client, destination, source, message_id):
    """Forward an ID from its source peer to a helper bot chat."""
    return await client.forward_messages(
        destination,
        int(message_id),
        from_peer=source,
    )


async def _wait_generation(client, bot, expected, started_at, links_channel):
    deadline = time.monotonic() + max(180, expected * 30)
    while time.monotonic() < deadline:
        history = await client.get_messages(bot, limit=12)
        complete = False
        for message in history:
            if message.date and message.date.timestamp() < started_at - 1:
                continue
            text = _message_text(message)
            match = re.search(r"Anime links completed\s*:\s*(\d+)\s*/\s*(\d+)", text, re.I)
            if match and int(match.group(1)) == expected and int(match.group(2)) == expected:
                complete = True
                break
        if complete:
            latest = await client.get_messages(links_channel, limit=1)
            return int(latest[0].id) if latest else 0
        await asyncio.sleep(2)
    raise TimeoutError(f"{bot}: generation did not report {expected}/{expected} completion")


async def _run(client, source_chat, first_id, last_id, links_channel, status_callback, payload_callback=None, exact_ids=None, cfg=None):
    if first_id <= 0 or last_id < first_id:
        raise ValueError("The source message range is invalid.")
    if exact_ids is None and last_id - first_id + 1 > 10000:
        raise ValueError("Maximum source range is 10,000 message IDs.")

    async def progress(text):
        if exact_ids is not None:
            await asyncio.to_thread(status_callback, text)
        else:
            status_callback(text)

    options = cfg or {}
    bots = options.get("helpers", HELPER_BOTS)
    prompt_timeout = options.get("prompt_timeout", PROMPT_TIMEOUT)
    batch_size = options.get("metadata_batch", 50)
    source = await client.get_entity(source_chat)
    messages = []
    source_metadata = {}
    if exact_ids is not None:
        wanted_ids = sorted({int(value) for value in exact_ids if int(value) > 0})
        if not wanted_ids:
            raise ValueError("The exact source message ID list is empty.")
        if len(wanted_ids) > 10000:
            raise ValueError("Maximum exact source list is 10,000 message IDs.")
        # Fetch bounded batches so large episode seasons do not accumulate
        # Telegram Message objects in memory. Keep only the IDs and captions
        # needed by the helper-bot mapper.
        for offset in range(0, len(wanted_ids), batch_size):
            batch = wanted_ids[offset:offset + batch_size]
            fetched = await client.get_messages(source, ids=batch)
            if fetched is None:
                fetched = []
            elif not isinstance(fetched, (list, tuple)):
                fetched = [fetched]
            by_id = {int(item.id): item for item in fetched if item is not None and getattr(item, "id", None)}
            missing = [value for value in batch if value not in by_id]
            if missing:
                raise RuntimeError("Processed source messages are no longer accessible: " + ", ".join(map(str, missing[:20])))
            for source_id in batch:
                message = by_id[source_id]
                if _is_service_or_empty(message):
                    raise RuntimeError("Processed source message {} has no media or content.".format(source_id))
                messages.append(source_id)
                source_metadata[source_id] = _message_text(message)[:1024]
    else:
        async for message in client.iter_messages(
            source, min_id=first_id - 1, max_id=last_id + 1, reverse=True
        ):
            if first_id <= int(message.id) <= last_id and not _is_service_or_empty(message):
                source_id = int(message.id)
                messages.append(source_id)
                source_metadata[source_id] = _message_text(message)[:1024]
    if not messages:
        raise RuntimeError("No usable messages were found in the selected source range.")

    recovery = options.get("_recheck")
    if exact_ids is not None and recovery:
        first, last = recovery["bounds"]
        if not 0 < first <= last or last - first >= 20000:
            raise RuntimeError("Select a valid generated link range.")
        allocation = recovery.get("allocation")
        manual = not allocation
        if manual:
            allocation = {bot: [] for bot in bots}
            allocation[bots[0]] = messages
        if sorted(mid for ids in allocation.values() for mid in ids) != sorted(messages):
            raise RuntimeError("Saved helper allocation differs from the processed message IDs.")
        outputs = [m async for m in client.iter_messages(
            links_channel, min_id=first - 1, max_id=last + 1, reverse=True)]
        verified = _verified_payloads(allocation, source_metadata, outputs, cfg, manual=manual)
        ids = sorted({item["message_id"] for item in verified})
        if len(ids) != len(messages):
            raise RuntimeError("Generated message IDs do not match the processed videos.")
        for item in verified:
            await asyncio.to_thread(payload_callback, item)
        return links_channel, ids[0], ids[-1], links_channel, ids, []


    saved = getattr(status_callback, "progress_state", None)
    store = getattr(status_callback, "save_progress", None)
    async def persist():
        if store:
            await asyncio.to_thread(store, copy.deepcopy(saved))

    if saved:
        allocation = saved["allocation"]
        if (saved["channel"] != links_channel or saved["source"] != source_chat
                or not set(allocation).issubset(bots)
                or sorted(i for ids in allocation.values() for i in ids) != sorted(messages)):
            raise RuntimeError("Saved route or source changed. Check existing links before retrying.")
        responders = list(allocation)
        before_id = saved["before"]
        sent_at_by_bot = saved["started"]
    else:
        # Snapshot the dedicated output channel before any bot can generate links.
        before = await client.get_messages(links_channel, limit=1)
        before_id = int(before[0].id) if before else 0

        # Shuffle once, then balance the random order across responding bots.
        random.shuffle(messages)
        sent_at_by_bot = {}
        responders = []
        # Start all configured sessions concurrently under the same timeout.
        prompt_results = await asyncio.gather(
            *(_start_collecting(client, bot, prompt_timeout) for bot in bots),
            return_exceptions=True,
        )
        for bot, result in zip(bots, prompt_results):
            if isinstance(result, Exception):
                if connection_failure(result):
                    raise result
                log.warning("%s prompt request failed: %s", bot, result)
                await progress(f"{bot}: prompt request failed; skipped.")
                continue
            sent_at, prompt = result
            if prompt is not None:
                responders.append(bot)
                sent_at_by_bot[bot] = sent_at
                await progress(f"{bot}: ready.")
            else:
                await progress(f"{bot}: prompt timed out; skipped.")

        if not responders:
            raise RuntimeError(f"No helper bot responded within {prompt_timeout} seconds.")

        allocation = {bot: [] for bot in responders}
        mappings = {q["key"]: q["helper"] for q in options.get("qualities", []) if q["helper"]}
        for message in messages:
            if mappings:
                from features.auto import _quality
                assigned_helper = mappings.get(_quality(source_metadata[message], cfg))
                if assigned_helper:
                    if assigned_helper not in allocation:
                        raise RuntimeError("The assigned File Bot did not respond.")
                    allocation[assigned_helper].append(message)
                    continue
            minimum = min(len(allocation[bot]) for bot in responders)
            choices = [bot for bot in responders if len(allocation[bot]) == minimum]
            allocation[random.choice(choices)].append(message)
        saved = dict(allocation=allocation, channel=links_channel, source=source_chat,
                     before=before_id, started=sent_at_by_bot, counts={}, launched=[], pending=None)
        await persist()
    checkpoint = options.get("_checkpoint") if exact_ids is not None else None
    if checkpoint:
        await asyncio.to_thread(checkpoint, allocation, before_id, None)
    for bot in responders:
        if not allocation[bot]:
            await client.send_message(bot, "/cancel")

    # Each responding bot is already in its /anime collection session.
    # Collection and count validation are retried before generation is clicked.
    ready = []
    for bot in responders:
        assigned = allocation[bot]
        if not assigned:
            continue
        expected = len(assigned)
        last_error = None
        if bot in saved["launched"]:
            ready.append((bot, expected, sent_at_by_bot[bot]))
            continue
        count = saved["counts"].get(bot, 0)
        if saved["pending"] == bot:
            panel, actual = await _find_count_panel(client, bot, sent_at_by_bot[bot], count + 1)
            if actual != count + 1:
                raise RuntimeError("Last forward unconfirmed. Check helper output before replay.")
            count += 1
            saved["counts"][bot] = count
            saved["pending"] = None
            await persist()
        for attempt in range(1 if store or exact_ids is not None else MAX_COUNT_RETRIES + 1):
            if attempt:
                sent_at, prompt = await _start_collecting(client, bot, prompt_timeout)
                if prompt is None:
                    last_error = RuntimeError(f"{bot}: retry prompt timeout")
                    continue
            else:
                sent_at = sent_at_by_bot[bot]
            try:
                for index, source_message_id in enumerate(assigned[count:], count + 1):
                    saved["pending"] = bot
                    await persist()
                    await _forward_range_message(client, bot, source, source_message_id)
                    saved["pending"] = None
                    saved["counts"][bot] = index
                    await persist()
                    await asyncio.sleep(options.get("forward_delay_ms", 120) / 1000)
                panel, actual = await _find_count_panel(client, bot, sent_at, expected,
                                                        options.get("count_timeout", COUNT_TIMEOUT))
                if panel is None or actual != expected:
                    last_error = RuntimeError(f"{bot}: expected {expected}, panel count was {actual!r}")
                    await progress(f"{bot}: count mismatch ({actual}/{expected}).")
                    continue
                button = None
                for row in (getattr(panel, "buttons", None) or []):
                    for candidate in row:
                        if "generate links" in str(candidate.text or "").lower():
                            button = candidate
                            break
                    if button:
                        break
                if not button:
                    last_error = RuntimeError(f"{bot}: Generate Links button missing")
                    continue
                break
            except Exception as exc:
                if store or exact_ids is not None:
                    raise RuntimeError("Unconfirmed helper collection. Automatic replay blocked.") from exc
                last_error = exc
                log.exception("Helper bot %s retry %s failed", bot, attempt + 1)
        else:
            raise RuntimeError(f"Failed to collect exact count from {bot}: {last_error}")

        # A timeout after the click may already have started generation.
        saved["launched"].append(bot)
        await persist()
        await button.click()
        ready.append((bot, expected, sent_at))
        await progress(f"{bot}: confirmed {expected}/{expected}; generation started.")

    expected_total = sum(count for _, count, _ in ready)
    await progress(f"All helper bots accepted {expected_total} messages; waiting for generation.")

    for bot, expected, started_at in ready:
        await _wait_generation(client, bot, expected, started_at, links_channel)

    latest = await client.get_messages(links_channel, limit=1)
    output_last_id = int(latest[0].id) if latest else 0
    if checkpoint:
        await asyncio.to_thread(checkpoint, allocation, before_id, output_last_id)
    generated_ids = []
    generated_payloads = []
    received_by_bot = {bot: 0 for bot, _, _ in ready}
    assigned_index = {bot: 0 for bot, _, _ in ready}
    expected_by_bot = {bot: expected for bot, expected, _ in ready}
    if exact_ids is not None:
        outputs = [m async for m in client.iter_messages(
            links_channel, min_id=before_id, max_id=output_last_id + 1, reverse=True)]
        batch = _verified_payloads(allocation, source_metadata, outputs, cfg)
        ids = sorted({item["message_id"] for item in batch})
        if len(ids) != expected_total:
            raise RuntimeError("Duplicate or missing generated message IDs.")
        if callable(payload_callback):
            for item in batch:
                await asyncio.to_thread(payload_callback, item)
            batch = []
        return links_channel, ids[0], ids[-1], links_channel, ids, batch
    if output_last_id > before_id:
        async for link_message in client.iter_messages(
            links_channel, min_id=before_id, max_id=output_last_id + 1, reverse=True
        ):
            for bot, _, _ in ready:
                if received_by_bot[bot] >= expected_by_bot[bot] or not _link_messages([link_message], bot):
                    continue
                source_id = allocation[bot][assigned_index[bot]]
                assigned_index[bot] += 1
                received_by_bot[bot] += 1
                generated_ids.append(int(link_message.id))
                payload = {
                    "message_id": int(link_message.id),
                    "text": _generated_link_text(link_message, source_metadata.get(source_id, "")),
                }
                if callable(payload_callback):
                    payload_callback(payload)
                else:
                    generated_payloads.append(payload)
                break
            if all(received_by_bot[bot] >= expected_by_bot[bot] for bot, _, _ in ready):
                break
    for bot, expected, _started in ready:
        if received_by_bot[bot] < expected:
            raise RuntimeError(f"{bot}: completion confirmed, but only {received_by_bot[bot]}/{expected} link posts were found.")
    generated_ids = sorted(set(generated_ids))
    if len(generated_ids) != expected_total:
        raise RuntimeError(f"Expected {expected_total} generated link posts, collected {len(generated_ids)}.")
    await progress(f"Generated and verified {len(generated_ids)}/{expected_total} links; captured channel messages directly.")
    return links_channel, generated_ids[0], generated_ids[-1], links_channel, generated_ids, generated_payloads


def _make_client(session, api_id, api_hash):
    from core.mtproto_limits import CoordinatedClient
    from telethon.sessions import StringSession
    return CoordinatedClient(StringSession(session), api_id, api_hash, flood_sleep_threshold=0)


async def _run_exclusive(source_chat, first_id, last_id, status_callback, payload_callback=None, exact_ids=None, cfg=None):
    """Serialize helper-bot sessions because helper bots share an output channel."""
    acquired = False
    while not acquired:
        check_pending()
        acquired = _RUN_LOCK.acquire(blocking=False)
        if not acquired:
            await asyncio.sleep(0.25)
    client = None
    try:
        api_id, api_hash, session, links_channel = _read_settings()
        if cfg:
            links_channel = cfg["links_channel"]
        client = _make_client(session, api_id, api_hash)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("MT_SESSION is not authorized. Regenerate it locally; do not paste it into chat.")
        return await _run(
            client, source_chat, int(first_id), int(last_id), links_channel,
            status_callback, payload_callback, exact_ids=exact_ids, cfg=cfg,
        )
    finally:
        try:
            if client is not None:
                await client.disconnect()
        finally:
            _RUN_LOCK.release()


async def run_range(source_chat, first_id, last_id, status_callback, payload_callback=None):
    return await _run_exclusive(
        source_chat, int(first_id), int(last_id), status_callback, payload_callback,
    )


async def run_ids(source_chat, message_ids, status_callback, payload_callback=None, cfg=None):
    """Generate File Bot links for an exact, pre-validated set of processed posts."""
    ids = sorted({int(value) for value in (message_ids or []) if int(value) > 0})
    if not ids:
        raise ValueError("The exact source message ID list is empty.")
    if len(ids) > 10000:
        raise ValueError("Maximum exact source list is 10,000 message IDs.")
    return await _run_exclusive(
        source_chat, ids[0], ids[-1], status_callback, payload_callback,
        exact_ids=ids, cfg=cfg,
    )

async def check_peers(cfg):
    """No writes. New peers need prior protocol evidence, not just a bot suffix."""
    api_id, api_hash, session, _ = _read_settings()
    client = _make_client(session, api_id, api_hash)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ValueError("File Bot account is unavailable.")
        for chat in (cfg["processing"][0], cfg["links_channel"]):
            peer = await client.get_entity(chat)
            if getattr(peer, "left", False) or getattr(peer, "noforwards", False) and chat == cfg["processing"][0]:
                raise ValueError("The account cannot read or forward the selected source.")
            await client.get_messages(peer, limit=1)
        for name in cfg["helpers"]:
            peer = await client.get_entity("@" + name)
            if not getattr(peer, "bot", False) or getattr(peer, "deleted", False):
                raise ValueError("Selected username is not an accessible bot.")
            if name not in HELPER_BOTS:
                history = await client.get_messages(peer, limit=60)
                incoming = [m for m in history if not getattr(m, "out", True)]
                texts = [_message_text(m).lower() for m in incoming]
                compatible = (any("send me the anime" in text for text in texts)
                              and any("files added" in text for text in texts)
                              and any("anime links completed" in text for text in texts)
                              and any("generate links" in str(b.text).lower()
                                      for m in incoming for row in (m.buttons or []) for b in row))
                if not compatible:
                    raise ValueError("No evidence this helper supports the existing /anime protocol.")
    finally:
        await client.disconnect()
