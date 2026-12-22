import asyncio
import io
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from aiogram.exceptions import TelegramRetryAfter
from telethon.errors import FloodWaitError
from core import mtproto_limits, telegram_limits as limits
from core.mongo_storage import _MemoryCollection
from features import auto


def response(seconds=None, ok=True):
    data = {"ok": ok, "result": {"message_id": 51}}
    if seconds is not None:
        data = {"ok": False, "error_code": 429, "parameters": {"retry_after": seconds}}
    return SimpleNamespace(json=lambda: data, status_code=429 if seconds else 200)


class TestRateLimits(TestCase):
    def setUp(self):
        self.now = 100.0
        self.db = _MemoryCollection()
        self.gate = limits.Deadlines(self.db, clock=lambda: self.now)
        for key, value in (("gate", self.gate),):
            p = patch.object(limits, key, value)
            p.start()
            self.addCleanup(p.stop)

    def sleep(self, seconds):
        self.now += seconds

    def test_waits_same_upload_for_all_durations(self):
        waits = [1, 10, 60, 300, 3600, 86400, 10]
        start = self.now
        stream = io.BytesIO(b"original")
        attempts = []

        def upload(url, **kwargs):
            attempts.append((self.now, kwargs["files"]["video"][1].read()))
            return response(waits[len(attempts) - 1] if len(attempts) <= len(waits) else None)

        session = SimpleNamespace(post=upload)
        with patch.object(limits.time, "sleep", self.sleep):
            result = limits.post(session, "sendVideo", files={"video": ("demo", stream, "video/mp4")})
        self.assertTrue(result.json()["ok"])
        self.assertEqual(attempts, [(start + sum(waits[:i]), b"original") for i in range(len(waits) + 1)])

    def test_restart_preserves_deadline_and_independent_scope(self):
        self.gate.defer("bot", 3600)
        self.gate.defer("bot", 10)
        self.now += 99
        restored = limits.Deadlines(self.db, clock=lambda: self.now)
        self.assertEqual(restored.remaining("mtproto"), 0)
        self.assertEqual(restored.remaining("bot"), 3501)
        with patch.object(limits.time, "sleep", self.sleep):
            restored.wait("bot")
        self.assertEqual(self.now, 3700)

    def test_cancellation_during_wait(self):
        self.gate.defer("bot", 86400)
        session = Mock()

        def check():
            if self.now >= 102:
                raise auto._AutoCancelled()

        with patch.object(limits.time, "sleep", self.sleep), limits.operation(check):
            with self.assertRaises(auto._AutoCancelled):
                limits.post(session, "sendMessage")
        self.assertEqual(self.now, 102)
        session.post.assert_not_called()

    def test_ambiguous_network_failure_after_wait_is_not_retried(self):
        session = Mock()
        session.post.side_effect = [response(60), TimeoutError(), response()]
        with patch.object(limits.time, "sleep", self.sleep), self.assertRaises(TimeoutError):
            limits.post(session, "sendMessage")
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(self.now, 160)

    def test_restart_during_rejected_delivery_does_not_duplicate(self):
        class Unique(_MemoryCollection):
            def insert_one(self, row):
                if self.find_one({"_id": row["_id"]}):
                    raise ValueError()
                return super().insert_one(row)

        items = Unique()
        job = {"job_id": "task", "uid": 7}
        session = Mock()
        session.post.side_effect = [response(10), response()]

        def tg(method, payload):
            return limits.post(session, method, json=payload).json()

        def deliver():
            auto._deliver_post(tg, job, -101, "episode", {"text": "demo"}, 1)

        with (
            patch.object(auto, "_ITEMS", items),
            patch.object(auto, "_JOBS", _MemoryCollection()),
            patch("features.anime._wait_destination_send_slot"),
        ):
            with patch.object(limits.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
                deliver()
            self.assertEqual(items.find_one({})["kind"], "waiting")
            with (
                patch.object(limits, "gate", limits.Deadlines(self.db, clock=lambda: self.now)),
                patch.object(limits.time, "sleep", self.sleep),
            ):
                deliver()
                deliver()
            self.assertEqual(self.now, 110)
            self.assertTrue(items.find_one({})["sent"])
            self.assertEqual(session.post.call_count, 2)

    def test_concurrent_limits_only_extend_deadline(self):
        workers = [threading.Thread(target=self.gate.defer, args=("bot", n)) for n in [1, 3600, 60, 10]]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(self.gate.remaining("bot"), 3600)
        self.assertEqual(self.db.count_documents({}), 1)

    def test_async_clients_resume_same_operation(self):
        async def advance(delay):
            self.sleep(delay)

        async def exercise():
            method = Mock()
            calls = []

            async def send(bot, arg):
                calls.append(arg)
                if len(calls) == 1:
                    raise TelegramRetryAfter(method=method, message="Rate limited", retry_after=10)
                return "ok"

            with patch.object(limits.asyncio, "sleep", advance):
                self.assertEqual(await limits.aiogram_request(send, None, method), "ok")
                self.assertEqual(calls, [method, method])
                client = object.__new__(mtproto_limits.CoordinatedClient)
                with patch.object(
                    mtproto_limits.TelegramClient,
                    "_call",
                    side_effect=[FloodWaitError(request=None, capture=60), "ok"],
                ) as run:
                    self.assertEqual(await client._call(None, method), "ok")
                    self.assertEqual(run.await_count, 2)
            self.assertEqual(self.now, 170)

        asyncio.run(exercise())

    def test_get_releases_rejection_and_streams_response(self):
        session, limited, stream = Mock(), Mock(status_code=429), Mock(status_code=200)
        limited.json.side_effect = ValueError()
        limited.headers = {"Retry-After": "10"}
        session.get.side_effect = [limited, stream]
        with patch.object(limits.time, "sleep", self.sleep):
            self.assertIs(limits.get(session, "file", stream=True), stream)
        self.assertEqual(self.now, 110)
        limited.close.assert_called_once()
        stream.json.assert_not_called()
        stream.close.assert_not_called()

    def test_cancellation_stops_broadcast_during_transport_wait(self):
        from features import allpromo

        cancelled = threading.Event()
        session = Mock()
        session.post.side_effect = [response(3600), response()]

        def send(method, payload):
            return limits.post(session, method, json=payload).json()

        with patch.object(limits.time, "sleep", lambda delay: cancelled.set()):
            status, _ = allpromo._copy_one(send, 1, 2, -1001, {}, cancelled)
        self.assertEqual(status, "cancelled")
        self.assertEqual(session.post.call_count, 1)
