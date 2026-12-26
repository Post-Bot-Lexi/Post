"""Offline task identity, media reuse and restart checks."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from core import media_reuse, telegram_limits as limits
from core.mongo_storage import _MemoryCollection
from features import anime, auto, change, copy_queue, forward


class MediaReuseTests(TestCase):
    def setUp(self):
        self.db = _MemoryCollection()
        self.addCleanup(media_reuse.configure, media_reuse._store)
        media_reuse.configure(self.db)

    def test_two_destinations_and_restart_upload_document_once(self):
        doc = {"file_id": "document", "file_unique_id": "unique-1", "file_name": "clip.mp4"}
        payloads = []
        def download(token, fid, path):
            Path(path).write_bytes(b"original")
        def post(url, data, timeout, files=None):
            if files:
                self.assertEqual(files["video"][1].read(), b"original")
            else:
                self.assertEqual(data["video"], "video-id")
            payloads.append((data, bool(files)))
            return Mock(json=lambda: {"ok": True, "result": {"message_id": 42, "video": {"file_id": "video-id"}}})
        def send(dest):
            return change._send_video("12:private", {"chat_id": dest, "caption": "Owner Caption",
                                      "video": "document", "cover": "cover-id"}, doc)
        with patch.object(change, "_download_cover", side_effect=download) as fetch, \
             patch.object(change, "_telegram_http_post", side_effect=post):
            with ThreadPoolExecutor(2) as pool:
                self.assertTrue(all(r["ok"] for r in pool.map(send, [-1, -2])))
            media_reuse.configure(self.db)
            self.assertTrue(send(-3)["ok"])
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual([flag for _,flag in payloads], [True, False, False])
        self.assertEqual({p["chat_id"] for p,_ in payloads}, {-1, -2, -3})
        self.assertTrue(all(p["caption"] == "Owner Caption" and p["cover"] == "cover-id" for p,_ in payloads))
        self.assertNotIn("private", str(self.db.find_one({})))

    def test_native_video_and_photo_never_download(self):
        with patch.object(change, "_download_cover") as fetch, patch.object(change, "_telegram_http_post") as post:
            post.return_value.json.return_value = {"ok": True}
            change._send_video("12:private", {"video": "native", "cover": "original"})
            self.assertEqual(post.call_args.kwargs["data"]["video"], "native")
            self.assertNotIn("files", post.call_args.kwargs)
            self.assertEqual(auto._photo_cover(None, 7, {"photo": [{}]}, "original"), "original")
            fetch.assert_not_called()
        self.assertEqual(self.db.count_documents({}), 0)

    def test_different_bots_cannot_reuse_converted_files(self):
        with media_reuse.conversion("100:first", "video", "clip") as (_, confirm):
            confirm("first-only")
        with media_reuse.conversion("200:second", "video", "clip") as (cached, _):
            self.assertIsNone(cached)

    def test_failed_upload_is_not_replayed_or_cached(self):
        with patch.object(change, "_download_cover", side_effect=lambda t,f,p: Path(p).touch()), \
             patch.object(change, "_telegram_http_post", side_effect=TimeoutError) as post:
            with self.assertRaises(TimeoutError):
                change._send_video("12:token", {"video": "file"}, {"file_id": "file"})
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.db.count_documents({}), 0)


class RecoveryTests(TestCase):
    def setUp(self):
        self.now = 50
        self.gate = limits.Deadlines(clock=lambda: self.now)
        patcher = patch.object(limits, "gate", self.gate)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.task = dict(queue_task_active=True, animeT_task_id="task", animeT_process_message_id=401,
                         step="links", posts=[{"text": "Episode {count}"}], destinations=[{"id": -1}, {"id": -2}])
        self.db = _MemoryCollection()

    def test_ready_posts_have_no_artificial_wait(self):
        tg = Mock(return_value={"ok": True, "result": {"message_id": 100}})
        with patch.object(limits.time, "sleep") as sleep:
            for i in range(4):
                self.assertTrue(anime._send_post_with_retry(tg, -1, {"text": "post"}, i)["ok"])
            sleep.assert_not_called()
        self.assertEqual(tg.call_count, 4)

    def test_restart_at_second_destination_and_exact_deadline(self):
        deliveries = []
        def tg(method, payload):
            if method == "sendMessage" and payload["chat_id"] < 0:
                deliveries.append((payload["chat_id"], self.now))
                if len(deliveries) == 2:
                    return {"ok": False, "error_code": 429, "parameters": {"retry_after": 90}}
            return {"ok": True, "result": {"message_id": 20}}
        with patch.object(anime, "_DB_COLLECTION", self.db), patch.object(anime, "_anime_queue_task_finished", return_value=True):
            with patch.object(limits.time, "sleep", side_effect=SystemExit), self.assertRaises(SystemExit):
                anime._send_round(tg, 7, self.task)
            saved = self.db.find_one({"_id": "7"})["state"]
            self.assertEqual(saved["pending_send"]["retry_at"], 140)
            self.assertIn("-1:0", saved["round_deliveries"])
            self.now += 13
            def advance(delay):
                self.now += delay
            with patch.object(limits.time, "sleep", advance):
                anime._send_round(tg, 7, saved)
            self.assertEqual(deliveries, [(-1, 50), (-2, 50), (-2, 140)])
            self.assertNotIn("pending_send", saved)

    def test_unknown_send_is_held_for_review(self):
        action = Mock(return_value={"ok": False, "description": "Timeout"})
        with patch.object(anime, "_DB_COLLECTION", self.db):
            anime._queued_send(None, 7, self.task, "-1:0", action)
            saved = self.db.find_one({"_id": "7"})["state"]
            self.assertFalse(anime._queued_send(None, 7, saved, "-1:0", action)["ok"])
            self.assertEqual(action.call_count, 1)
            tg = Mock(return_value={"ok": True})
            anime._anime_queue_offer_recovery(tg, 7, saved, "Review")
            self.assertIn("animeT:queue:missing", str(tg.call_args))
            self.assertNotIn("animeT:queue:continue", str(tg.call_args))

    def test_interrupted_final_report_never_republishes_posts(self):
        with patch.object(anime, "_DB_COLLECTION", self.db), patch.object(anime, "_anime_queue_task_finished", return_value=True):
            with self.assertRaises(SystemExit):
                anime._finish_report(Mock(side_effect=SystemExit), 7, self.task, "Final report")
            saved = self.db.find_one({"_id": "7"})["state"]
            self.assertEqual(saved["step"], "report_pending")
            tg = Mock(return_value={"ok": True})
            anime._finish_report(tg, 7, saved, saved["pending_report"])
            self.assertEqual(tg.call_count, 1)
            self.assertEqual(tg.call_args.args[0], "editMessageText")
            self.assertEqual(tg.call_args.args[1]["message_id"], 401)

    def test_copy_crash_between_confirmations_and_during_final_report(self):
        self.db.insert_one({"uid": 7, "_id": "job", "sequence": 1, "mid": 400, "status": "queued",
                            "first": [{"message_id": i} for i in (1, 2)], "last": None, "source": 7,
                            "count": 2, "destinations": [{"id": -10}]})
        sent, reports = [], []
        def tg(method, payload):
            if method == "copyMessage":
                sent.append(payload["message_id"])
            if method == "editMessageText" and "Complete" in payload["text"]:
                reports.append(payload["message_id"])
                if len(reports) == 1:
                    raise SystemExit
            return {"ok": True, "result": {"message_id": 555}}
        def interrupt(transport, *args, **kwargs):
            kwargs["cursor"].update(offset=0, copied=0)
            transport("copyMessage", {"message_id": 1, "chat_id": -10})
            raise SystemExit
        def run(send_range):
            copy_queue._run(tg, 7, {}, copy_queue.tasks(7), threading.Event(), send_range)
        with patch.object(copy_queue, "_ITEMS", self.db):
            with self.assertRaises(SystemExit):
                run(interrupt)
            self.assertEqual(copy_queue.tasks(7)[0]["cursor"]["offset"], 1)
            with self.assertRaises(SystemExit):
                run(forward._send_range)
            self.assertEqual(copy_queue.tasks(7)[0]["status"], "reporting")
            run(forward._send_range)
            self.assertEqual(sent, [1, 2])
            self.assertEqual(reports, [400, 400])
            self.assertEqual(copy_queue.tasks(7), [])

    def test_cancel_after_restart_without_a_conversation(self):
        message = {"from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": "/cancel"}
        with patch.object(change, "_STATES", {}), patch.object(change, "_queue_count", return_value=1), \
                patch.object(change, "_queue_clear") as clear_change, patch.object(anime, "_get_state", return_value=None), \
                patch.object(anime, "_anime_queue_count", return_value=1), patch.object(anime, "_anime_queue_clear") as clear_anime, \
                patch.object(anime, "_anime_queue_delete_starters"), patch.object(forward, "_STATES", {}), \
                patch.object(copy_queue, "_ITEMS", self.db):
            self.db.insert_one({"uid": 7, "_id": "job", "status": "waiting", "sequence": 1})
            for feature in (forward, anime, change):
                feature.handle_message(message, Mock(), lambda _: False, {7})
                feature.handle_message(dict(message, superseding_workflow=True), Mock(), lambda _: True, {7})
            self.assertEqual(len(copy_queue.tasks(7)), 1)
            clear_change.assert_not_called()
            clear_anime.assert_not_called()
            for feature in (forward, anime, change):
                feature.handle_message(message, Mock(), lambda _: True, {7})
            self.assertEqual(copy_queue.tasks(7), [])
            clear_change.assert_called_once_with(7)
            clear_anime.assert_called_once_with(7)

    def test_recovery_buttons_attach_to_the_original_report(self):
        tg = Mock(return_value={"ok": True})
        self.task.update(step="report_pending", queue_control_panel_id=400)
        with patch.object(anime, "_DB_COLLECTION", self.db):
            self.assertTrue(anime._anime_queue_offer_recovery(tg, 7, self.task, "Continue"))
            self.assertEqual(tg.call_args.args[0], "editMessageReplyMarkup")
            self.assertEqual(tg.call_args.args[1]["message_id"], 401)
            self.assertEqual(self.db.find_one({"_id": "7"})["state"]["queue_control_panel_id"], 401)

    def test_broadcast_restart_after_first_receipt_and_during_second_send(self):
        from features import allpromo
        state = {"step": "sending", "cancel_event": threading.Event()}
        deliveries = []
        def tg(method, payload):
            if method == "copyMessage":
                deliveries.append(payload["chat_id"])
                if len(deliveries) == 2:
                    raise SystemExit
            return {"ok": True, "result": {"message_id": 301}}
        update = self.db.update_one
        def stop_at_first_receipt(query, values):
            result = update(query, values)
            if values["$set"].get("offset") == 1:
                raise SystemExit
            return result
        with patch.object(allpromo, "_STATES", {7: state}), patch.object(allpromo, "_PENDING", self.db):
            with patch.object(self.db, "update_one", side_effect=stop_at_first_receipt), self.assertRaises(SystemExit):
                allpromo._run_delivery(tg, 7, state, 8, [-1, -2, -3], None)
            self.assertEqual(deliveries, [-1])
            allpromo._STATES.clear()
            with patch.object(allpromo, "_start", allpromo._run_delivery), self.assertRaises(SystemExit):
                allpromo.recover_pending(tg, lambda _: True, {7}, self.db)
            allpromo._STATES.clear()
            allpromo.recover_pending(tg, lambda _: True, {7}, self.db)
            self.assertEqual(deliveries, [-1, -2])
            self.assertEqual(allpromo._STATES[7]["step"], "review")
            self.assertEqual(self.db.find_one({"_id": 7})["offset"], 1)
