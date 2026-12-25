"""Rate-limit coordination for this deployment's Bot API and MTProto clients.

Only a *confirmed rejection* is repeated. An I/O failure is returned to the
caller for its operation-specific read or uncertain-delivery policy.
"""

import asyncio
import logging
import math
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

log = logging.getLogger(__name__)
_guard = ContextVar("telegram_guard", default=None)
_checkpoint = ContextVar("telegram_checkpoint", default=None)


@contextmanager
def operation(check=None, checkpoint=None):
    guard = _guard.set(check or _guard.get())
    pending = _checkpoint.set(checkpoint or _checkpoint.get())
    try:
        yield
    finally:
        _guard.reset(guard)
        _checkpoint.reset(pending)


class OperationCancelled(Exception):
    """A queued operation was explicitly cancelled while waiting for Telegram."""


@contextmanager
def cancellable(event):
    def check():
        if event is not None and event.is_set():
            raise OperationCancelled()

    with operation(check if event is not None else None):
        yield


def check_pending():
    check = _guard.get()
    if check:
        check()


def rejected(data, status=0, headers=None):
    value = (data.get("parameters") or {}).get("retry_after")
    if value is None and str(data.get("error_code")) != "429" and status != 429:
        return None
    if value is None:
        value = (headers or {}).get("Retry-After", 1)
    try:
        return max(1, math.ceil(float(value)))
    except (TypeError, ValueError, OverflowError):
        return 1


def call(tg, method, payload, *, check=None, cancel_event=None):
    """Handle explicit rejections from adapters that return Bot API dictionaries."""
    return retry(lambda: tg(method, payload), check=check, cancel_event=cancel_event)


def retry(action, *, check=None, cancel_event=None):
    """Retry an identical operation only when Telegram explicitly rejected it."""
    while True:
        check_pending()
        if check:
            check()
        result = action()
        if not isinstance(result, dict) or result.get("ok"):
            return result
        delay = rejected(result)
        if delay is None:
            return result
        checkpoint = _checkpoint.get()
        deadline = gate.clock() + delay
        if checkpoint:
            checkpoint(deadline)
        remaining = max(0, deadline - gate.clock()) if checkpoint else delay
        if cancel_event is None:
            time.sleep(remaining)
        elif cancel_event.wait(remaining):
            raise OperationCancelled()
        check_pending()
        if check:
            check()
        if checkpoint:
            checkpoint(None)


class Deadlines:
    def __init__(self, collection=None, clock=time.time):
        self.collection = collection
        self.clock = clock
        self.lock = threading.Lock()
        self.until = {}
        if collection is not None:
            for row in collection.find({"until": {"$gt": clock()}}):
                self.until[row["_id"]] = row["until"]

    def defer(self, scope, seconds):
        deadline = self.clock() + seconds
        with self.lock:
            self.until[scope] = max(self.until.get(scope, 0), deadline)
        if self.collection is not None:
            self.collection.update_one({"_id": scope}, {"$max": {"until": deadline}}, upsert=True)
        log.warning("telegram_rate_limit scope=%s seconds=%s", scope, seconds)
        return deadline

    def remaining(self, scope):
        with self.lock:
            return max(0, self.until.get(scope, 0) - self.clock())

    def wait(self, scope, check=None, *, until=0):
        while True:
            check_pending()
            if check:
                check()
            delay = self.remaining(scope)
            if until:
                delay = max(delay, until - self.clock())
            if not delay:
                return
            time.sleep(min(delay, 1) if check or _guard.get() else delay)

    async def wait_async(self, scope):
        while True:
            check_pending()
            delay = self.remaining(scope)
            if not delay:
                return
            await asyncio.sleep(min(delay, 1) if _guard.get() else delay)


gate = Deadlines()


def configure(collection):
    global gate
    gate = Deadlines(collection)


def get(session, url, **kwargs):
    """Keep successful file bodies streaming. Read only rejected requests."""
    while True:
        gate.wait("bot")
        response = session.get(url, **kwargs)
        if getattr(response, "status_code", 0) != 429:
            return response
        try:
            try:
                data = response.json()
            except (TypeError, ValueError):
                data = {}
            delay = rejected(data if isinstance(data, dict) else {}, 429, response.headers)
        finally:
            response.close()
        gate.defer("bot", delay)


def post(session, url, *args, check=None, **kwargs):
    """Repeat the same JSON or multipart request after each HTTP 429."""
    files = kwargs.get("files") or {}
    streams = []
    for value in files.values():
        stream = value[1] if isinstance(value, (list, tuple)) and len(value) > 1 else value
        if hasattr(stream, "tell"):
            streams.append((stream, stream.tell()))
    pending = None
    while True:
        gate.wait("bot", check)
        if pending:
            for stream, offset in streams:
                stream.seek(offset)
            if _checkpoint.get():
                _checkpoint.get()(None)
            check_pending()
            if check:
                check()
        response = session.post(url, *args, **kwargs)
        # Bot API successes cannot be rate-limit rejections. Let the caller
        # decode each successful payload once, especially large sticker sets.
        if getattr(response, "status_code", None) == 200:
            return response
        try:
            data = response.json()
        except (TypeError, ValueError):
            data = {}
        delay = rejected(
            data if isinstance(data, dict) else {},
            getattr(response, "status_code", 0),
            getattr(response, "headers", {}),
        )
        if delay is None:
            return response
        response_close = getattr(response, "close", None)
        if response_close:
            response_close()
        pending = gate.defer("bot", delay)
        if _checkpoint.get():
            _checkpoint.get()(pending)


async def aiogram_request(make_request, bot, method):
    from aiogram.exceptions import TelegramRetryAfter

    # Polling must stay responsive to /cancel while sends are delayed.
    scope = "poll" if type(method).__name__ == "GetUpdates" else "bot"
    while True:
        await gate.wait_async(scope)
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as exc:
            await asyncio.to_thread(gate.defer, scope, max(1, math.ceil(exc.retry_after)))
