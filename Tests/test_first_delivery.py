import unittest
from unittest.mock import Mock, patch

from core import delivery_pin
from core.mongo_storage import _MemoryCollection
from features import anime, auto, change, replace_media


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.jobs, self.items = _MemoryCollection(), _MemoryCollection()
        storage = patch.object(auto, "_collections", return_value=(self.jobs, self.items))
        storage.start()
        self.addCleanup(storage.stop)
        self.uid = 917432
        self.addCleanup(auto._STATES.pop, self.uid, None)

    def tg(self, method, data):
        self.calls.append((method, data))
        return {"ok": True, "result": {"message_id": 100 + len(self.calls)}}

    def pins(self):
        return [(p["chat_id"], p["message_id"]) for m, p in self.calls if m == "pinChatMessage"]

    def test_scope_and_failure(self):
        state = {}
        seen = []

        def denied(method, data):
            seen.append((method, delivery_pin.allowed(-2, 42), delivery_pin.allowed(-2, 43),
                         data["disable_notification"]))
            raise TimeoutError()

        self.assertFalse(delivery_pin.first(denied, state, -2, 42))
        self.assertFalse(delivery_pin.allowed(-2, 42))
        delivery_pin.first(denied, state, -2, 43)
        self.assertEqual(seen, [("pinChatMessage", True, False, True)])

    def test_auto_pin_priority(self):
        with patch.object(auto, "_save_job"):
            for first, heading, expected in [(1, True, 1), (1, False, 2), (5, True, 3), (5, False, 4)]:
                job = {"first_episode": first}
                with patch.object(auto, "_settings", return_value={"episode_heading_enabled": heading, "season_heading_enabled": heading}):
                    for mid, part in enumerate(["starter-season", "starter-details",
                                                "5:episode-number", "5:anime-template"], 1):
                        auto._pin_final(self.tg, job, -1, part, mid)
                self.assertEqual(self.pins()[-1], (-1, expected))
        self.assertEqual(len(self.pins()), 4)

    def test_change_ranges(self):
        state = {}
        for dest in (-10, -20):
            change._copy_change_range(self.tg, -3, 1, 2, dest, None, [], 0,
                                      source_message_override={"video": {"file_id": "v"}}, pin_state=state)
        self.assertEqual(self.pins(), [(-10, 101), (-20, 104)])

    def test_anime_starters(self):
        job = {"animeT_starter_messages": [{"message_id": 9}, {"message_id": 10}],
               "destinations": [{"id": -22}, {"id": -23}]}
        with patch.object(anime, "_persist_state"):
            for _ in range(2):
                self.assertEqual(anime._animeT_deliver_saved_starters(self.tg, self.uid, job), [])
        self.assertEqual(self.pins(), [(-22, 101), (-23, 104)])

    def seed(self):
        for i in (2, 1):
            self.jobs.insert_one({"uid": self.uid, "_id": str(i), "job_id": str(i),
                                  "queue_index": i, "status": "active", "step": "queued"})

    def test_one_start_despite_report_and_cleanup_failures(self):
        self.seed()
        sent = []
        def advance(tg, job):
            return auto._save_job(job, step="delivery")
        with (patch.object(auto, "_start_worker", side_effect=lambda tg, j: auto._run_job(tg, j) or True),
              patch.object(auto, "_scan_range", side_effect=advance),
              patch.object(auto, "_run_delivery", side_effect=lambda tg, j: sent.append(j["job_id"])),
              patch.object(auto, "_finish_panel", side_effect=[TimeoutError(), {"ok": False}, {"ok": True}, {"ok": True}]),
              patch.object(self.items, "delete_many", side_effect=[OSError(), None])):
            self.assertTrue(auto._begin_queue(self.tg, self.uid))
            self.assertFalse(auto._begin_queue(self.tg, self.uid))
        self.assertEqual(sent, ["1", "2"])
        self.assertEqual(auto._active_jobs(self.uid), [])
        self.assertEqual(len(list(self.jobs.find({"uid": self.uid, "status": "cleanup_pending"}))), 1)

    def test_completed_data_kept_through_last_report(self):
        self.seed()
        auto._put_item("1", "item", {"kind": "source"})
        seen = []
        def report(tg, job, notice):
            seen.append(bool(auto._get_item("1", "item")))
            return {"ok": True}
        with (patch.object(auto, "_start_worker", side_effect=lambda tg, j: auto._run_job(tg, j) or True),
              patch.object(auto, "_scan_range", side_effect=lambda tg, j: auto._save_job(j, step="delivery")),
              patch.object(auto, "_run_delivery", return_value=True),
              patch.object(auto, "_finish_panel", side_effect=report)):
            auto._begin_queue(self.tg, self.uid)
        self.assertEqual(seen, [True, True])
        self.assertIsNone(auto._get_item("1", "item"))
        self.assertIsNone(self.jobs.find_one({"uid": self.uid}))

    def test_validation_stop_preserves_queue(self):
        self.seed()
        with (patch.object(auto, "_start_worker", side_effect=lambda tg, j: auto._run_job(tg, j) or True),
              patch.object(auto, "_scan_range", return_value=False)):
            auto._begin_queue(self.tg, self.uid)
            self.assertFalse(auto._begin_queue(self.tg, self.uid))
        self.assertEqual([j["step"] for j in auto._active_jobs(self.uid)], ["scanning", "queued"])

    def test_mixed_cover_and_photo_replacement(self):
        media = {"type": "photo", "media": "new-photo"}
        batch = replace_media.Batch(media=media, panel=8)
        for i, content in enumerate([{"video": {"file_id": "original"}}, {"photo": [{}]},
                                     {"video": {"file_id": "another"}}], 1):
            msg = dict(content, caption="Keep", caption_entities=[{"type": "bold", "offset": 0, "length": 4}],
                       has_media_spoiler=True, show_caption_above_media=True, media_group_id="album",
                       reply_markup={"inline_keyboard": [[{"text": "link", "url": "https://example.org"}]]},
                       forward_origin={"type": "channel", "chat": {"id": -71, "type": "channel"}, "message_id": i})
            key, payload = replace_media.target(msg, media)
            batch.posts[key] = payload
        ui = Mock()
        ui.tg = self.tg
        ui._edit_source_permission.return_value = (True, "")
        replace_media._apply(ui, self.uid, batch)
        self.assertEqual(len(self.calls), 3)
        for i, (method, payload) in enumerate(self.calls, 1):
            self.assertEqual(method, "editMessageMedia")
            self.assertEqual((payload["chat_id"], payload["message_id"]), (-71, i))
            self.assertEqual(payload["reply_markup"], msg["reply_markup"])
            data = payload["media"]
            self.assertEqual(data["caption"], "Keep")
            self.assertEqual(data["caption_entities"], msg["caption_entities"])
            self.assertTrue(data["has_spoiler"] and data["show_caption_above_media"])
            if i == 2:
                self.assertEqual((data["type"], data["media"]), ("photo", "new-photo"))
                self.assertNotIn("cover", data)
            else:
                self.assertEqual((data["type"], data["cover"]), ("video", "new-photo"))
                self.assertEqual(data["media"], "original" if i == 1 else "another")

    def test_twenty_two_tasks_with_optional_blocked_second_scan(self):
        for blocked in (False, True, "exception"):
            for i in range(1, 23):
                self.jobs.insert_one(dict(uid=self.uid, _id=str(i), job_id=str(i), queue_index=i,
                                          status="active", step="queued", panel_message_id=i))
            events = []
            def advance(stage, next_step):
                def run(tg, job):
                    events.append((stage, job["queue_index"]))
                    return auto._save_job(job, step=next_step)
                return run
            def scan(tg, job):
                if blocked and job["queue_index"] == 2:
                    if blocked == "exception":
                        raise RuntimeError("Invalid episode range")
                    auto._save_job(job, step="scan_failed")
                    return False
                return auto._save_job(job, step="change")
            with (patch.object(auto, "_start_worker", side_effect=lambda tg, j: auto._run_job(tg, j) or True),
                  patch.object(auto, "_scan_range", side_effect=scan),
                  patch.object(auto, "_run_change", side_effect=advance("change", "filebots_ready")),
                  patch.object(auto, "_run_filebots", side_effect=advance("links", "delivery")),
                  patch.object(auto, "_run_delivery", side_effect=lambda tg, j: events.append(("post", j["queue_index"])))):
                self.assertTrue(auto._begin_queue(self.tg, self.uid))
                if blocked:
                    self.assertEqual(events, [("change", 1)])
                    auto._STATES.pop(self.uid, None)
                    pending = auto._load_job(self.uid)
                    self.assertEqual(pending["job_id"], "2")
                    blocked = False
                    auto._scan_action(self.tg, pending, "auto:retry")
                self.assertEqual(events, [("change", i) for i in range(1, 23)] +
                                 [(s, i) for i in range(1, 23) for s in ("links", "post")])
                self.assertFalse(auto._active_jobs(self.uid))
