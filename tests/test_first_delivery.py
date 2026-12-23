import unittest
from unittest.mock import patch

from core import delivery_pin
from core.mongo_storage import _MemoryCollection
from features import anime, auto, change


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
            for first, heading, expected in [(1, True, 2), (5, True, 3), (5, False, 4)]:
                job = {"first_episode": first}
                with patch.object(auto, "_settings", return_value={"episode_heading_enabled": heading}):
                    for mid, part in enumerate(["starter-season", "starter-details",
                                                "5:episode-number", "5:anime-template"], 1):
                        auto._pin_final(self.tg, job, -1, part, mid)
                self.assertEqual(self.pins()[-1], (-1, expected))
        self.assertEqual(len(self.pins()), 3)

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
              patch.object(auto, "_finish_panel", side_effect=[TimeoutError(), {"ok": False}]),
              patch.object(self.items, "delete_many", side_effect=[OSError(), None])):
            self.assertTrue(auto._begin_queue(self.tg, self.uid))
            self.assertFalse(auto._begin_queue(self.tg, self.uid))
        self.assertEqual(sent, ["1", "2"])
        self.assertEqual(auto._active_jobs(self.uid), [])
        self.assertEqual(self.jobs.find_one({"_id": "1"})["status"], "cleanup_pending")

    def test_validation_stop_preserves_queue(self):
        self.seed()
        with (patch.object(auto, "_start_worker", side_effect=lambda tg, j: auto._run_job(tg, j) or True),
              patch.object(auto, "_scan_range", return_value=False)):
            auto._begin_queue(self.tg, self.uid)
            self.assertFalse(auto._begin_queue(self.tg, self.uid))
        self.assertEqual([j["step"] for j in auto._active_jobs(self.uid)], ["scanning", "queued"])
