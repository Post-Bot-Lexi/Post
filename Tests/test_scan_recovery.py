import unittest
from unittest.mock import patch

from core.mongo_storage import _MemoryCollection
from features import anime, auto


from configured_installation import setUpModule

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.jobs = _MemoryCollection()
        self.items = _MemoryCollection()
        self.calls = []
        for p in (patch.object(auto, "_collections", return_value=(self.jobs, self.items)),
                  patch.object(auto, "_STATES", {}), patch.object(auto, "_RUNNING", set()),
                  patch.object(auto, "_CANCEL_REQUESTED", set())):
            p.start()
            self.addCleanup(p.stop)

    def seed(self, name, step, index=1, uid=44, **extra):
        self.jobs.insert_one(dict(_id=name, job_id=name, status="active", step=step, uid=uid,
                                  panel_message_id=index, queue_index=index, **extra))

    def tg(self, method, payload):
        self.calls.append((method, payload))
        return {"ok": True, "result": {"message_id": payload.get("message_id") or 500 + len(self.calls)}}

    def recover(self):
        auto.recover_pending(self.tg, lambda u: True, {44})
        return self.calls[0][1]["reply_markup"]["inline_keyboard"]

    def tap(self, data, mid=None):
        if mid is None:
            mid = self.calls[0][1]["message_id"]
        cq = {"from": {"id": 44}, "data": data,
              "message": {"chat": {"type": "private", "id": 44}, "message_id": mid}}
        auto.handle_callback(cq, self.tg, lambda u: True, {44})

    def test_same_panel_recovery_and_continue_in_order(self):
        self.seed("first", "queued")
        self.seed("second", "queued", 2)
        rows = self.recover()
        self.assertEqual(self.calls[0][0], "editMessageText")
        self.assertEqual(self.calls[0][1]["message_id"], 2)
        self.assertIn("Saved tasks: 2", self.calls[0][1]["text"])
        with patch.object(auto, "_start_worker", return_value=True) as start:
            self.tap(rows[0][0]["callback_data"], 1)
            start.assert_not_called()
            self.tap(rows[0][0]["callback_data"])
            self.assertEqual(start.call_args.args[1]["job_id"], "first")

    def test_confirm_remove_scoped_to_owner(self):
        self.seed("a", "delivery")
        self.seed("b", "queued", 2)
        self.seed("other", "queued", uid=45)
        self.tap(self.recover()[-1][0]["callback_data"])
        self.assertEqual(len(auto._active_jobs(44)), 2)
        confirm = self.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.tap(confirm)
        self.assertEqual(auto._active_jobs(44), [])
        self.assertEqual(len(auto._active_jobs(45)), 1)

    def test_link_retry_and_regeneration_guard(self):
        self.seed("a", "filebots_interrupted", link_window={"bounds": [41, 42]})
        self.assertIn("Retry Existing Links", str(self.recover()))
        with patch.object(auto, "_start_worker") as start:
            self.tap("auto:regen:a")
            self.tap("auto:agree:invalid:a")
            start.assert_not_called()
            self.tap("auto:recheck:a")
            start.assert_called_once()
            self.assertTrue(start.call_args.args[1]["recheck"])

    def test_old_link_job_needs_user_range(self):
        self.seed("a", "filebots_started")
        self.recover()
        with patch.object(auto, "_start_worker") as start:
            self.tap("auto:recheck:a")
            start.assert_not_called()
            auto.handle_message({"from": {"id": 44}, "chat": {"type": "private", "id": 44},
                                 "message_id": 601, "text": "41 42"}, self.tg, lambda u: True, {44})
            start.assert_called_once()
            self.assertEqual(start.call_args.args[1]["link_window"]["bounds"], [41, 42])

    def test_forwarded_link_boundaries_resume_and_preserve_queue(self):
        cfg = auto.policy.defaults()
        channel = int(cfg["links_channel"])
        self.seed("a", "filebots_interrupted", auto_settings=cfg,
                  link_window={"bounds": None, "allocation": {"OneFileBot": [101]}})
        self.seed("b", "queued", 2)
        self.recover()
        def forward(post_id, chat_id=channel):
            return auto.handle_message({
                "from": {"id": 44}, "chat": {"type": "private", "id": 44},
                "message_id": 601 + post_id, "text": "Episode 1 480p",
                "forward_origin": {"type": "channel", "chat": {"id": chat_id},
                                   "message_id": post_id}}, self.tg, lambda u: True, {44})
        with patch.object(auto, "_start_worker") as start:
            self.tap("auto:bounds:a")
            forward(41, -100999)
            self.assertIsNone(self.jobs.find_one({"_id": "a"}).get("link_first_input"))
            forward(41)
            self.assertEqual(self.jobs.find_one({"_id": "a"})["link_first_input"], 41)
            self.assertIn("LAST", self.calls[-1][1]["text"])
            auto._STATES.clear()
            self.calls.clear()
            self.recover()
            self.assertIn("First post saved (ID 41)", self.calls[0][1]["text"])
            forward(40)
            forward(20041)
            forward(42, -100999)
            start.assert_not_called()
            forward(42)
            start.assert_called_once()
            job = start.call_args.args[1]
            self.assertTrue(job["recheck"])
            self.assertFalse(job["await_bounds"])
            self.assertIsNone(job["link_first_input"])
            self.assertEqual(job["link_window"], {"bounds": [41, 42],
                                                   "allocation": {"OneFileBot": [101]}})
            self.assertEqual(self.jobs.find_one({"_id": "b"})["step"], "queued")

    def test_sequential_post_links_and_legacy_forward(self):
        cfg = auto.policy.defaults()
        channel = int(cfg["links_channel"])
        self.seed("a", "filebots_started", auto_settings=cfg, await_bounds=True)
        def send(**fields):
            return auto.handle_message({
                "from": {"id": 44}, "chat": {"type": "private", "id": 44},
                "message_id": 601, **fields}, self.tg, lambda u: True, {44})
        with patch.object(auto, "_start_worker") as start:
            send(text="https://t.me/c/999/41")
            send(text=f"https://t.me/c/{str(channel)[4:]}/41")
            self.assertEqual(self.jobs.find_one({"_id": "a"})["link_first_input"], 41)
            start.assert_not_called()
            send(text="501 536", forward_from_chat={"id": channel},
                 forward_from_message_id=42)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[1]["link_window"]["bounds"], [41, 42])

    def test_back_clears_partial_link_range(self):
        self.seed("a", "filebots_interrupted", await_bounds=True, link_first_input=41)
        self.recover()
        self.tap("auto:back:a")
        saved = self.jobs.find_one({"_id": "a"})
        self.assertFalse(saved["await_bounds"])
        self.assertIsNone(saved["link_first_input"])

    def test_legacy_queue_exposes_blocker_after_change_and_continues_after_recheck(self):
        self.seed("ten", "filebots_ready", 10)
        self.seed("thirteen", "filebots_interrupted", 13, link_window={"bounds": [41, 42]})
        self.seed("fourteen", "queued", 14)
        with patch.object(auto, "_start_worker") as start:
            self.assertIsNone(auto._next_task(self.tg, 44))
            start.assert_not_called()
            panel = self.calls[0][1]
            self.assertIn("#10", panel["text"])
            self.assertIn("#13", panel["text"])
            self.assertEqual(auto._load_job(44)["job_id"], "thirteen")
            self.tap(panel["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
            start.assert_called_once()
            self.assertTrue(start.call_args.args[1]["recheck"])
            self.assertEqual(auto._next_task(self.tg, 44)["job_id"], "fourteen")
            self.assertEqual(self.jobs.find_one({"_id": "ten"})["step"], "filebots_ready")

    def test_unsafe_restart(self):
        self.seed("a", "delivery_uncertain")
        self.assertNotIn("Continue", str(self.recover()))
        with patch.object(auto, "_start_worker") as start:
            self.tap("auto:resume:a")
            self.tap("auto:retry:a")
            start.assert_not_called()

    def test_resume_checkpoint(self):
        self.seed("a", "scanning", scan_done=8)
        with patch.object(auto, "_start_worker") as start:
            self.tap(self.recover()[0][0]["callback_data"])
            self.assertEqual(start.call_args.args[1]["scan_done"], 8)

    def test_skip_only_current(self):
        self.seed("a", "scan_failed")
        self.seed("b", "queued", 2)
        with patch.object(auto, "_start_worker", return_value=True) as start:
            self.tap(self.recover()[0][1]["callback_data"])
            self.tap("auto:skip:a")
            start.assert_called_once()
            self.assertEqual(start.call_args.args[1]["job_id"], "b")
        self.assertEqual([j["job_id"] for j in auto._active_jobs(44)], ["b"])

    def test_retry_reads_every_id_again(self):
        self.seed("a", "missing", first_id=7, last_id=9, source_chat_id=-18, scan_done=3,
                  scan_sources=2, scan_issues=["old"], scan_mode="sequence", first_episode=10, last_episode=10)
        self.seed("b", "queued", 2)
        auto._put_item("a", "stale", {"kind": "source"})
        auto._put_item("b", "other", {"kind": "source"})
        def inspect(tg, uid, chat, mid):
            q = ["480ᴘ", "720р", "1080𝒫"][mid - 7]
            return mid, {"video": {"file_id": "v"}, "caption": "Episode 12 [38] " + q}, None
        with patch.object(auto, "_inspect_one", side_effect=inspect) as scan, \
             patch.object(auto, "_start_worker", side_effect=auto._scan_range):
            self.recover()
            self.tap("auto:retry:a")
            self.assertEqual(scan.call_count, 3)
        self.assertEqual(auto._load_job(44)["step"], "change")
        self.assertIsNone(auto._get_item("a", "stale"))
        self.assertIsNotNone(auto._get_item("b", "other"))

    def test_unicode_quality(self):
        for q in ("480", "720", "1080"):
            for p in ("ᴘ", "ᴾ", "𝙿", "Ｐ", "р", "Ρ", "ρ", "🅿️", "Ⓟ", "ᵖ", " \u200bP", "p̲"):
                self.assertEqual(auto._quality("Quality: " + q + p), q, p)
        self.assertEqual(auto._quality("७२०р"), "720")
        self.assertEqual(auto._quality("١٠٨٠ᴘ"), "1080")
        self.assertIsNone(auto._quality("480ᴘ / 720р"))
        self.assertIsNone(auto._quality("480pixels"))

    def test_anime_exact_retry(self):
        state = dict(range_panel_id=501, step="range_incomplete", bulk_source_chat_id=-71,
                     bulk_range_first_id=50, bulk_range_last_id=55, range_exact_source_ids=[50, 55],
                     auto_generated_links=True, button_refs=[{"text": "480p"}], range_scan_issues=["old"])
        cq = {"from": {"id": 44}, "data": "anime:rescan",
              "message": {"chat": {"type": "private", "id": 44}, "message_id": 501}}
        with patch.object(anime, "_get_state", return_value=state), \
             patch.object(anime, "_persist_state", return_value=True), patch.object(anime.threading, "Thread") as thread:
            anime._anime_range_panel(self.tg, 44, state)
            self.assertIn("anime:rescan", str(self.calls))
            for _ in range(2):
                anime.handle_callback(cq, self.tg, lambda u: True, {44})
            thread.assert_called_once()
            self.assertIs(thread.call_args.kwargs["target"], anime._anime_links_range_worker)
            self.assertEqual(thread.call_args.kwargs["args"][3:], (50, 55, -71, [50, 55], None))
