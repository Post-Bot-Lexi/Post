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


    def test_multiple_quality_resume_keeps_receipts_and_pending_edit(self):
        from features import change
        db = _MemoryCollection()
        task = dict(change_task_id="multi", multiple_quality=True, quality_final=1,
                    caption="Episode {count}", progress_message_id=700, destination_ids=[-11, -12])
        db.insert_one({"_id": "7:multi", "uid": 7, "task": task})
        sends, edits = [], []
        markup = {"inline_keyboard": [[{"text": "Watch Now", "url": "https://example.org"}]]}
        sources = [{"message_id": mid, "video": {"file_id": str(mid)}, "reply_markup": markup}
                   for mid in (21, 22)]

        def tg(method, payload):
            if method == "copyMessage":
                self.assertEqual(payload["reply_markup"], markup)
                sends.append((payload["chat_id"], payload["message_id"]))
                return {"ok": True, "result": {"message_id": 100 + payload["message_id"]}}
            if method == "editMessageCaption":
                self.assertEqual(payload["reply_markup"], markup)
                key = payload["chat_id"], payload["message_id"]
                edits.append(key)
                if key == (-12, 122) and edits.count(key) == 1:
                    raise SystemExit
            return {"ok": True, "result": {"message_id": payload.get("message_id", 0)}}

        def run(job):
            return change._copy_multiple_quality_rounds(
                tg, 7, job, -10, 21, 22, [-11, -12], "token", source_messages=sources)
        with patch.object(change, "_QUEUE_ITEMS_COLLECTION", db):
            with self.assertRaises(SystemExit):
                run(task)
            saved = db.find_one({"_id": "7:multi"})["task"]
            self.assertEqual(saved["change_delivery_cursors"]["-12"]["phase"], "editing")
            self.assertEqual(saved["change_delivery_cursors"]["-11"]["message_id"], 22)
            self.assertIn("Total deliveries: 4", run(saved))
            self.assertCountEqual(sends, [(d, m) for d in (-11, -12) for m in (21, 22)])
            self.assertEqual(edits.count((-12, 122)), 2)
            self.assertEqual(len(edits), 5)

    def test_change_wait_preserves_rejection_and_blocks_unknown_result(self):
        from features import change
        db = _MemoryCollection()
        db.insert_one({"_id": "7:job", "uid": 7, "task": {"change_task_id": "job"}})
        session = Mock()
        session.post.side_effect = [response(29), TimeoutError(), response()]

        def send():
            saved = db.find_one({"_id": "7:job"})["task"]
            receipt = change._ChangeReceipt(7, saved, -1001)
            receipt.send(8, lambda: limits.post(session, "copyMessage").json())
        with patch.object(change, "_QUEUE_ITEMS_COLLECTION", db):
            with patch.object(limits.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
                send()
            self.now += 12
            with patch.object(limits.time, "sleep", self.sleep), self.assertRaises(TimeoutError):
                send()
            self.assertEqual(self.now, 129)
            with self.assertRaises(change._ChangeQueueCheckpointFailed):
                send()
            self.assertEqual(session.post.call_count, 2)

    def test_broadcast_restarts_at_rejected_recipient_only(self):
        from features import allpromo
        pending, session = _MemoryCollection(), Mock()
        session.post.side_effect = [response(), response(45), response(), response()]
        calls = []

        def tg(method, payload):
            if method == "copyMessage":
                calls.append((payload["chat_id"], self.now))
                return limits.post(session, method, json=payload).json()
            return {"ok": True, "result": {"message_id": 101}}

        state = {"step": "sending", "cancel_event": threading.Event()}
        with patch.object(allpromo, "_PENDING", pending), patch.object(allpromo, "_STATES", {7: state}):
            with patch.object(limits.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
                allpromo._run_delivery(tg, 7, state, 8, [-11, -12, -13], None)
            self.assertEqual(pending.find_one({"_id": 7})["offset"], 1)
            allpromo._STATES.clear()
            self.now += 10
            # Use the task's own deadline even when no global deadline survives.
            with patch.object(limits, "gate", limits.Deadlines(clock=lambda: self.now)), \
                    patch.object(limits.time, "sleep", self.sleep):
                allpromo.recover_pending(tg, lambda _: True, {7}, pending)
                allpromo._STATES[7]["worker"].join(3)
            self.assertEqual(calls, [(-11, 100), (-12, 100), (-12, 145), (-13, 145)])
            self.assertIsNone(pending.find_one({"_id": 7}))
            self.assertEqual(allpromo._STATES[7]["step"], "finished")

    def test_cancel_forgets_rejected_broadcast_before_restart(self):
        from features import allpromo
        pending = _MemoryCollection()
        state = {"step": "sending", "cancel_event": threading.Event()}
        with patch.object(allpromo, "_PENDING", pending), patch.object(allpromo, "_STATES", {7: state}):
            transition = allpromo._checkpoint(7, state, {"source_mid": 8})
            transition(3600)
            allpromo._cancel(state)
            self.assertIsNone(pending.find_one({"_id": 7}))
            with self.assertRaises(limits.OperationCancelled):
                transition(None)


class CopyCheckpointTests(TestCase):
    def test_two_destinations_restart_and_single_recovery_claim(self):
        from features import copy_queue, forward

        now = [100.0]
        deadlines, items = _MemoryCollection(), _MemoryCollection()
        gate = limits.Deadlines(deadlines, clock=lambda: now[0])
        items.insert_one({"uid": 7, "_id": "one", "sequence": 1, "mid": 101, "status": "queued",
                          "first": [{"message_id": i} for i in range(1, 5)], "last": None,
                          "source": 7, "count": 4, "destinations": [{"id": -11}, {"id": -12}]})
        sends, reports = [], []
        session = Mock()

        def post(url, json):
            key = (json["chat_id"], json["message_id"])
            sends.append(key)
            if key == (-12, 3) and sends.count(key) == 1:
                return response(37)
            return response()

        session.post.side_effect = post

        def tg(method, payload):
            if method == "copyMessage":
                return limits.post(session, method, json=payload).json()
            if method == "editMessageText":
                reports.append(payload)
            return {"ok": True}

        with (patch.object(copy_queue, "_ITEMS", items), patch.object(forward, "_STATES", {}),
              patch.object(limits, "gate", gate)):
            with patch.object(limits.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
                copy_queue._run(tg, 7, {}, copy_queue.tasks(7), threading.Event(), forward._send_range)
            saved = copy_queue.tasks(7)
            checkpoint = saved[0]
            self.assertEqual(checkpoint["status"], "waiting")
            self.assertEqual(checkpoint["cursor"]["destination"], 1)
            self.assertEqual(checkpoint["cursor"]["offset"], 2)
            self.assertEqual(checkpoint["retry_at"], 137)
            now[0] += 15
            restored = limits.Deadlines(deadlines, clock=lambda: now[0])
            with (patch.object(limits, "gate", restored),
                  patch.object(limits.time, "sleep", lambda t: now.__setitem__(0, now[0] + t))):
                forward.recover_pending(tg, lambda _: True, {7}, lambda _: [(7, 101)])
                forward._STATES[7]["worker"].join(3)
                copy_queue._run(tg, 7, {}, saved, threading.Event(), forward._send_range)
            self.assertEqual(now[0], 137)
            self.assertEqual(sends, [(-11, i) for i in (1, 2, 3, 4)] + [(-12, i) for i in (1, 2, 3, 3, 4)])
            self.assertEqual(copy_queue.tasks(7), [])
            self.assertEqual([r["message_id"] for r in reports], [101, 101])
            self.assertEqual(reports[-1]["text"].count("4 copied"), 2)

    def test_cancel_while_owning_retry_prevents_resume(self):
        from features import copy_queue
        db = _MemoryCollection()
        key = {"uid": 7, "_id": "one"}
        db.insert_one(dict(key, status="running"))
        with patch.object(copy_queue, "_ITEMS", db):
            checkpoint = copy_queue._checkpoint(key, {"offset": 3})
            checkpoint(500)
            copy_queue.clear(7)
            with self.assertRaises(limits.OperationCancelled):
                checkpoint(None)
            self.assertFalse(copy_queue.tasks(7))
